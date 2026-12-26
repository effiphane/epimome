"""离线回归测试。仅使用模拟响应，不访问网站、不写数据。"""
import io
import runpy
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
import requests
import scrape_and_build as sb


def page(html, code=200):
    r = requests.Response()
    r.status_code = code
    r._content = html.encode()
    return r


EMPTY = '<p>今週の出走馬はいません。</p>'
RACE = ('<section class="EntryHorseList_Block"><section class="EntryHorseList_RaceBlock">'
        '<li><a class="EntryHorseList_HorseName" href="/horse/123/">Test</a></li>'
        '</section></section>')
LIST = ('<table class="horse_list_table"><tr></tr><tr><td></td>'
        '<td><a href="/horse/123/">Test</a></td>' + '<td></td>' * 10 + '</tr></table>')


class GuardTests(unittest.TestCase):
    def setUp(self):
        mock = patch.object(sb.requests, 'get')
        self.get = mock.start()
        self.addCleanup(mock.stop)

    def test_valid_list(self):
        self.get.return_value = page(LIST)
        self.assertIn('Test', sb.scrape_list('1'))

    def test_partial_list(self):
        self.get.side_effect = [page(LIST + '<a href="?page=2">2</a>'), page('', 403)]
        with patch.object(sb.time, 'sleep'), self.assertRaises(RuntimeError):
            sb.scrape_list('1')

    def test_layout(self):
        for html in ['<input type=password>', '<table class="horse_list_table"></table>']:
            self.get.return_value = page(html)
            with self.assertRaises(RuntimeError):
                sb.scrape_list('1')

    def test_error_redaction(self):
        self.get.side_effect = requests.Timeout('secret-marker')
        out = io.StringIO()
        with patch.object(sb.time, 'sleep'), redirect_stdout(out), self.assertRaises(RuntimeError):
            sb.scrape_list('1')
        self.assertIn('Timeout', out.getvalue())
        self.assertNotIn('secret-marker', out.getvalue())

    def test_valid_week(self):
        self.get.return_value = page(RACE)
        with patch.object(sb, 'filter_false_runners', side_effect=lambda rows: rows):
            self.assertEqual(len(sb.scrape_thisweek()), 4)

    def test_short_week(self):
        self.get.side_effect = [page(RACE)] + [page(EMPTY)] * 3
        with patch.object(sb, 'filter_false_runners', side_effect=lambda rows: rows), self.assertRaises(RuntimeError):
            sb.scrape_thisweek()

    def test_failed_week_no_writes(self):
        for response in (page('', 429), page('<input type=password>' + EMPTY), page('unexpected')):
            self.get.return_value = response
            with patch.object(sb, 'write_thisweek') as write, patch.object(sb, 'check_cookie_status') as check:
                with self.assertRaises(RuntimeError):
                    runpy.run_module('scrape_thisweek_only', run_name='__main__')
                write.assert_not_called()
                check.assert_not_called()

    def test_empty_week_no_writes(self):
        self.get.return_value = page(EMPTY)
        with patch.object(sb, 'check_cookie_status') as check, patch.object(sb, 'write_thisweek') as write:
            with self.assertRaises(SystemExit) as exit_info:
                runpy.run_module('scrape_thisweek_only', run_name='__main__')
            self.assertEqual(exit_info.exception.code, 0)
            check.assert_not_called()
            write.assert_not_called()


if __name__ == '__main__':
    unittest.main()
