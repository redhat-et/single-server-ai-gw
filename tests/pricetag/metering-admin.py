#!/usr/bin/env python3
"""Management clients must use service APIs without resetting user state."""
from pathlib import Path
import io
import json
import sys
import unittest
import urllib.error
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts/pricetag'))
import metering_admin

class ListingTest(unittest.TestCase):
    def call(self, resource, pages, method='GET', payload=None):
        self.requests=[]
        def opened(req, timeout):
            self.requests.append(req)
            page=next(pages)
            if isinstance(page,Exception):raise page
            return io.BytesIO(json.dumps(page).encode())
        with patch.object(metering_admin.os,'geteuid',return_value=0), \
             patch.object(Path,'read_text',return_value='synthetic-secret'), \
             patch.object(metering_admin.urllib.request,'build_opener') as build:
            build.return_value.open.side_effect=opened
            return metering_admin.request(method,resource,payload)

    def test_reads_all_user_and_budget_pages_with_resource_specific_limits(self):
        for resource,limit,key in [('users',500,lambda i:{'user_id':str(i)}),
                                   ('budgets',50,lambda i:{'scope':'user','principal':str(i)})]:
            with self.subTest(resource=resource):
                rows=[key(i) for i in range(3)]
                self.assertEqual(self.call(resource,iter([
                    {'data':rows[:2],'has_more':True},
                    {'data':rows[2:],'has_more':False}])),rows)
                self.assertEqual([r.full_url for r in self.requests],[
                    f'http://127.0.0.1:18087/api/v1/management/{resource}?limit={limit}&offset=0',
                    f'http://127.0.0.1:18087/api/v1/management/{resource}?limit={limit}&offset=2'])
                self.assertTrue(all(r.get_header('Authorization')=='Bearer synthetic-secret' for r in self.requests))

    def test_legacy_arrays_empty_pages_and_unpaginated_operations(self):
        self.assertEqual(self.call('users',iter([[{'user_id':'one'}]])),[{'user_id':'one'}])
        self.assertEqual(self.call('budgets',iter([{'data':[],'has_more':False,'default_monthly_usd':5}])),[])
        for resource,method,value in [('prices','GET',[{'Model':'example'}]),
                                      ('users','PUT',{'user_id':'one'}),
                                      ('policy','GET',{'enforced':True})]:
            self.assertEqual(self.call(resource,iter([value]),method,{'subject':'one'} if method=='PUT' else None),value)
            self.assertNotIn('?',self.requests[0].full_url)
            self.assertEqual(len(self.requests),1)

    def test_invalid_or_nonadvancing_listing_never_returns_partial_results(self):
        invalid=[{'data':[],'has_more':True},{'data':[],'has_more':'false'},
                 {'data':[]},{'data':None,'has_more':False},[None],
                 {'data':[{}],'has_more':False},
                 {'data':[{'user_id':'one'},{'user_id':'one'}],'has_more':False}]
        for page in invalid:
            with self.subTest(page=page),self.assertRaises(ValueError):
                self.call('users',iter([page]))
        for last in ({'data':[{'user_id':'one'}],'has_more':False},[{'user_id':'two'}]):
            with self.subTest(last=last),self.assertRaises(ValueError):
                self.call('users',iter([{'data':[{'user_id':'one'}],'has_more':True},last]))

    def test_listing_bound_and_later_http_failure_are_errors(self):
        with patch.object(metering_admin,'MAX_LIST_ROWS',1),self.assertRaises(ValueError):
            self.call('users',iter([{'data':[{'user_id':'one'},{'user_id':'two'}],'has_more':False}]))
        error=urllib.error.HTTPError('http://127.0.0.1',500,'private failure',{},io.BytesIO(b'sensitive body'))
        with self.assertRaisesRegex(ValueError,'HTTP 500 for users') as raised:
            self.call('users',iter([{'data':[{'user_id':'one'}],'has_more':True},error]))
        self.assertNotIn('sensitive',str(raised.exception))
        self.assertEqual(len(self.requests),2)

    def test_page_bytes_rows_and_budget_identities_are_bounded(self):
        with patch.object(metering_admin,'MAX_PAGE_BYTES',10),self.assertRaisesRegex(ValueError,'page bound'):
            self.call('users',iter([{'data':[],'has_more':False}]))
        with self.assertRaises(ValueError):
            self.call('budgets',iter([{'data':[{'scope':'user','principal':str(i)} for i in range(51)],
                                      'has_more':False}]))
        for rows in ([{'scope':'user'}],[{'scope':'user','principal':['invalid']}],
                     [{'scope':'user','principal':'same'}]*2):
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                self.call('budgets',iter([{'data':rows,'has_more':False}]))

    def test_requests_keep_redirect_and_proxy_protection(self):
        self.assertIsNone(metering_admin.NoRedirect().redirect_request(None,None,302,'',{},'https://example.com'))
        with patch.object(metering_admin.os,'geteuid',return_value=0), \
             patch.object(Path,'read_text',return_value='synthetic-secret'), \
             patch.object(metering_admin.urllib.request,'build_opener') as build:
            build.return_value.open.side_effect=lambda *a,**k:io.BytesIO(b'{"data":[],"has_more":false}')
            metering_admin.request('GET','users')
            handlers=build.call_args.args
            self.assertEqual(handlers[0].proxies,{})
            self.assertIsInstance(handlers[1],metering_admin.NoRedirect)

class ProvisioningTest(unittest.TestCase):
    @patch('metering_admin.request')
    @patch('metering_admin.os.geteuid',return_value=0)
    def test_rotation_preserves_budget_and_role(self,uid,request):
        metering_admin.provision('alice')
        request.assert_called_once_with('PUT','users',{'subject':'alice'})

    @patch('metering_admin.request')
    @patch('metering_admin.os.geteuid',return_value=0)
    def test_explicit_budget_is_separate_api_operation(self,uid,request):
        metering_admin.provision('alice','Alice',5)
        self.assertEqual(request.call_args_list[0].args,('PUT','users',{'subject':'alice','name':'Alice'}))
        self.assertEqual(request.call_args_list[1].args,('PUT','budgets',{'subject':'alice','monthly_usd':5}))

    @patch('metering_admin.request')
    @patch('metering_admin.os.geteuid',return_value=0)
    def test_reject_invalid_identity_budget_and_admin(self,uid,request):
        for subject,budget,admin in [("bad'subject",5,False),('alice',float('nan'),False),('alice',0,False),('alice',.001,False),('alice',5,True)]:
            with self.assertRaises(ValueError):metering_admin.provision(subject,budget=budget,admin=admin)
        request.assert_not_called()

class PricingTest(unittest.TestCase):
    @patch('metering_admin.request')
    def test_existing_upstream_rate_needs_no_alias_copy(self, request):
        request.return_value = [{'Model': 'upstream-model'}]
        metering_admin.ensure_prices([{'id': 'external/model', 'model': 'upstream-model', 'provider': 'external'}])
        request.assert_called_once_with('GET', 'prices')

    @patch('metering_admin.request')
    def test_explicit_source_populates_billed_id_once(self, request):
        request.return_value = [{'Model': 'source-model'}]
        models = [{'id': alias, 'model': 'upstream-model', 'provider': 'external'}
                  for alias in ('external/one', 'external/two')]
        metering_admin.ensure_prices(models, {m['id']: 'source-model' for m in models})
        self.assertEqual(request.call_count, 2)
        request.assert_called_with('PUT', 'prices', {
            'model': 'upstream-model', 'provider': 'external', 'source_model': 'source-model'})

    @patch('metering_admin.request')
    def test_missing_rate_uses_service_fallback_without_writes(self, request):
        request.return_value = []
        metering_admin.ensure_prices([{'id': 'external/model', 'model': 'missing-model', 'provider': 'external'}])
        request.assert_called_once_with('GET', 'prices')

if __name__=='__main__':unittest.main()
