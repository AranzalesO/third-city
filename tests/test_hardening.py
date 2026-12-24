"""
Regression tests for brand matching, aliases and security hardening.

No API calls. Run with: python -m unittest tests.test_hardening
"""

import json
import os
import sys
import tempfile
import unittest

# Point the app at a throwaway folder before importing it, so tests can never
# touch real campaigns or reports.
_DATA = tempfile.TemporaryDirectory()
os.environ['DATA_DIR'] = _DATA.name
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import openpyxl
import web_app
from analyzer import BrandAnalyzer
from api_clients import PLATFORM_MODELS, describe_error, _is_fatal_error
from config_manager import ConfigManager
from report_generator import ReportGenerator


def make_config(**overrides):
    config = ConfigManager.__new__(ConfigManager)
    config.config = {
        'campaign_name': 'Test', 'target_brand': 'Dr Martens',
        'competitors': ['UGG', 'COS', 'Birkenstock'], 'brand_aliases': {},
        'models': [], 'keywords': {}, 'queries': ['q'], 'runs_per_query': 1,
        'platforms': {'chatgpt': True}, **overrides}
    return config


class BrandMatching(unittest.TestCase):
    def brands(self, text, **overrides):
        return BrandAnalyzer(make_config(**overrides)).extract_brands_from_response(text)

    def test_names_inside_other_words_do_not_count(self):
        for text in ('Reviews suggest sizing up', 'a rugged sole', 'they cost more'):
            self.assertEqual(self.brands(text), [], text)

    def test_real_mentions_count(self):
        for text in ('UGG', 'uggs', "Ugg's range", '**UGG**', '(UGG)', 'UGG.', 'ugg.com'):
            self.assertEqual(self.brands(text), ['UGG'], text)
        self.assertEqual(self.brands('Dr. Martens'), ['Dr Martens'])

    def test_aliases(self):
        aliases = {'Dr Martens': ['Docs', 'DMs'], 'Birkenstock': ['Birks']}
        self.assertEqual(self.brands('My Docs beat my Birks', brand_aliases=aliases),
                         ['Dr Martens', 'Birkenstock'])
        self.assertEqual(self.brands('Read the documents', brand_aliases=aliases), [])

    def test_position_uses_earliest_name_or_alias(self):
        self.assertEqual(self.brands('Docs, then UGG, then Dr Martens',
                                     brand_aliases={'Dr Martens': ['Docs']}),
                         ['Dr Martens', 'UGG'])

    def test_domains(self):
        analyzer = BrandAnalyzer(make_config(brand_aliases={'Dr Martens': ['Docs']}))
        find = analyzer.extract_brands_from_domains
        self.assertEqual(find(['cosmopolitan.com', 'costco.com', 'docs.google.com']), [])
        self.assertEqual(find(['drmartens.com', 'cos.com', 'shop.birkenstock.co.uk']),
                         ['Dr Martens', 'COS', 'Birkenstock'])

    def test_same_brand_in_different_case_is_one_brand(self):
        self.assertEqual(make_config(competitors=['COS', 'Cos']).get_all_brands(),
                         ['Dr Martens', 'COS'])


class WebApp(unittest.TestCase):
    def setUp(self):
        web_app.time.sleep = lambda seconds: None  # skip /configure's disk wait
        self.client = web_app.app.test_client()

    def configure(self, **overrides):
        form = {'campaign_name': 'Test', 'target_brand': 'Dr Martens',
                'competitors': 'Birkenstock, COS, Cos', 'queries_text': 'q1',
                'runs_per_query': '5', 'platforms': 'gemini', **overrides}
        response = self.client.post('/configure', data=form)
        self.assertTrue(response.location.endswith('/run'), response.location)
        with open(os.path.join(web_app.CONFIG_FOLDER, 'config.json')) as f:
            return json.load(f)

    def test_aliases_are_saved(self):
        config = self.configure(target_aliases='Docs, DMs, docs',
                                competitor_aliases='birkenstock: Birks\nNike: Swoosh')
        self.assertEqual(config['brand_aliases'],
                         {'Dr Martens': ['Docs', 'DMs'], 'Birkenstock': ['Birks']})
        self.assertEqual(config['competitors'], ['Birkenstock', 'COS'])
        page = self.client.get('/run').get_data(as_text=True)
        self.assertIn('Nike: Swoosh', page)  # the ignored line is reported
        self.assertIn('Birks', page)

    def test_runs_are_capped(self):
        self.assertEqual(self.configure(runs_per_query='99999')['runs_per_query'], 100)

    def test_other_sites_cannot_send_commands(self):
        attacks = ({'Sec-Fetch-Site': 'cross-site'}, {'Sec-Fetch-Site': 'same-site'},
                   {'Origin': 'https://evil.example'}, {'Origin': 'null'})
        report = os.path.join(web_app.OUTPUT_FOLDER, 'keep.xlsx')
        open(report, 'w').close()
        for headers in attacks:
            for path in ('/delete/keep.xlsx', '/start_analysis', '/configure',
                         '/stop_analysis', '/reset_state'):
                self.assertEqual(self.client.post(path, headers=headers).status_code, 403)
        self.assertTrue(os.path.exists(report))
        self.assertNotIn('Access-Control-Allow-Origin', self.client.get(
            '/status', headers={'Origin': 'https://evil.example'}).headers)

    def test_own_pages_can(self):
        for headers in ({'Sec-Fetch-Site': 'same-origin'}, {'Origin': 'http://localhost'}):
            self.assertEqual(self.client.post('/stop_analysis', headers=headers).status_code, 200)

    def test_only_reports_can_be_downloaded(self):
        with open(os.path.join(web_app.OUTPUT_FOLDER, 'checkpoint.json'), 'w') as f:
            f.write('{}')
        try:
            self.assertEqual(self.client.get('/download/checkpoint.json').status_code, 302)
        finally:
            os.remove(f.name)

    def test_health_is_minimal(self):
        self.assertEqual(set(self.client.get('/health').get_json()), {'commit', 'storage'})

    def test_internal_errors_stay_on_the_server(self):
        self.configure()
        with open(os.path.join(web_app.CONFIG_FOLDER, 'config.json'), 'w') as f:
            f.write('{broken')
        web_app.run_analysis_background()
        body = self.client.get('/status').get_data(as_text=True)
        self.assertIn('reference', body)
        for leak in ('Traceback', 'web_app.py', 'JSONDecodeError', _DATA.name.split(os.sep)[-1]):
            self.assertNotIn(leak, body)


class ProviderErrors(unittest.TestCase):
    def test_descriptions_never_echo_the_raw_error(self):
        cases = {
            "Error code: 429 - {'code': 'insufficient_quota'}": 'no API credit left on this account',
            'Error code: 401 - Incorrect API key provided: sk-proj-***abcd': 'the API key is missing or was rejected',
            'Error code: 429 - Rate limit reached in organization org-401x': 'rate limit reached',
            "Error code: 404 - {'code': 'model_not_found'}": 'the configured AI model is no longer available',
            'something odd': 'unexpected provider error',
        }
        for raw, expected in cases.items():
            self.assertEqual(describe_error(raw), expected)

    def test_retired_model_stops_the_platform(self):
        self.assertTrue(_is_fatal_error("{'code': 'model_not_found'}"))


class Report(unittest.TestCase):
    def test_unsafe_name_formula_and_context(self):
        config = make_config(campaign_name='../A/B: test', brand_aliases={'Dr Martens': ['Docs']})
        result = {'query': '=1+1', 'query_brands': [('Dr Martens', 100)], 'organic_competitors': [],
                  'total_runs': 1, 'sources': [], 'models': [], 'key_messages': {}}
        path = ReportGenerator(config).create_report({'ChatGPT': [result]}, web_app.OUTPUT_FOLDER)
        self.assertEqual(os.path.dirname(os.path.abspath(path)), os.path.abspath(web_app.OUTPUT_FOLDER))
        book = openpyxl.load_workbook(path)
        self.assertEqual(book['ChatGPT']['A2'].data_type, 's')
        info = ' '.join(str(c.value) for row in book['Campaign Info'] for c in row)
        self.assertIn(PLATFORM_MODELS['chatgpt'], info)
        self.assertIn('Dr Martens: Docs', info)


if __name__ == '__main__':
    unittest.main()
