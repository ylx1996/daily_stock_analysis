"""Cross-session email behavior, not investment performance."""
import io
import json
import re
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from scripts.restore_digest import restore
from src.notification_sender.dashboard_email import dashboard_email_bodies
from src.notification_sender.email_sender import EmailSender
from src.services.digest_edition import Edition, edition_prompt, BJ, sessions


GROUPS = '银行:600016,601398,000001;科技:AAPL,NVDA;ETF:QQQ'


def report(scores=(58, 56, 56), level='8.88'):
    names = [('民生银行', '600016'), ('工商银行', '601398'), ('平安银行', '000001'),
             ('Apple', 'AAPL'), ('Nvidia', 'NVDA')]
    rows = [f'⚪ **{name}({code})**: 观望 | 评分 {score} | 震荡 | 价位：站上{level}{"美元" if code.isalpha() else "元"}再评估'
            for (name, code), score in zip(names, scores)]
    return '# 决策仪表盘\n\n## 📊 分析结果摘要\n\n' + '\n'.join(rows) + '\n\n---\n\n原始详情'


def bar(day):
    return dict(date=day, high=9.04, low=8.84, close=8.96, volume=134, pct_chg=1.47,
                data_source='test', ma5=8.79, ma10=8.761, ma20=8.8815)


class DigestTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'journal.json'
        self.enterContext(patch('src.services.digest_edition.benchmark_returns', return_value={}))

    def send(self, day, hour, text, bars=None, groups=GROUPS, save=True):
        when = datetime.fromisoformat(f'2026-12-{day:02}T{hour:02}:20:00').replace(tzinfo=BJ)
        edition = Edition(when, self.path, lambda c: (bars or {}).get(c, []))
        plain, html = dashboard_email_bodies(text, groups, edition)
        if save:
            edition.record(when + timedelta(minutes=5))
        self.assertTrue(plain.endswith('原始详情'))
        self.assertIn('原始详情', html)
        return plain, html

    def test_evening_checks_first_plan_not_rerun_or_new_resistance(self):
        self.send(25, 8, report(level='8.88'))
        self.send(25, 8, report(level='9.88'))
        plain, html = self.send(25, 18, report(level='9.04'), {'601398': [bar('2026-12-25')]})
        for body in (plain, re.sub(r'<[^>]+>', '', html)):
            self.assertIn('早报核对', body)
            self.assertIn('收盘高于8.88元', body)
            self.assertIn('9.04元', body)
            self.assertNotIn('9.88元', body)
            self.assertNotIn('买入条件已满足', body)

    def test_missing_late_stale_and_invalid_bars_cannot_confirm(self):
        self.send(25, 8, report(), save=False)
        good = {'601398': [bar('2026-12-25')]}
        self.assertNotIn('早报核对', self.send(25, 18, report(), good)[0])
        self.send(25, 10, report())
        self.assertNotIn('早报核对', self.send(25, 18, report(), good)[0])
        self.send(25, 8, report())
        for item in [bar('2026-12-24'), dict(bar('2026-12-25'), low=10),
                     dict(bar('2026-12-25'), is_partial_bar=True), dict(bar('2026-12-25'), volume=0)]:
            self.assertNotIn('早报核对', self.send(25, 18, report(), {'601398': [item]})[0])

    def test_conditional_plan_keeps_ma_volume_and_distinct_holder_warning(self):
        context = ('\n## ⚪ 工商银行 (601398)\n'
                   '| 🆕 **空仓者** | 等收盘放量站稳8.88元，且MA5>MA10>MA20。 |\n'
                   '| 💼 **持仓者** | 跌破8.75元先预警；跌破7.77元止损。 |\n'
                   '| MA10 | 8.748 |\n')
        plan = report() + context
        when = datetime(2026, 12, 25, 8, tzinfo=BJ)
        morning = Edition(when, self.path, lambda c: [])
        text, _ = dashboard_email_bodies(plan, GROUPS, morning)
        self.assertIn('持仓预警：跌破8.75元', text.split('---')[0])
        morning.record(when)
        bars = {'601398': [bar('2026-12-25'), dict(bar('2026-12-24'), volume=100)]}
        review = self.send(25, 18, report(), bars)[0]
        for value in ('未跌破8.75元', '均线多头未形成', '成交量为前日1.34倍', '收盘高于8.88元'):
            self.assertIn(value, review)
        self.assertNotIn('7.77元', review)

    def test_weekly_summary_counts_checks_not_returns(self):
        self.send(25, 8, report())
        self.send(25, 18, report(), {'601398': [bar('2026-12-25')]})
        weekend = self.send(26, 18, report())[0]
        self.assertIn('本周核对 1', weekend)
        self.assertNotIn('胜率', weekend)

    def test_session_lags_ties_rank_and_unstable_membership(self):
        for day, values in [(18, (50, 50, 52)), (24, (58, 47, 48)), (25, (58, 52, 55))]:
            self.send(day, 8 if day == 25 else 18, report(values))
        text = self.send(25, 18, report((56, 58, 56)))[0]
        self.assertIn('1日 +8', text)
        self.assertIn('5日 +6', text)
        self.assertIn('2/3 上调', text)
        self.assertIn('第3→第1', text)
        self.assertIn('第1→并列第2', text)
        self.assertNotIn('20日 ', text)
        self.assertNotIn('1日 ', self.send(25, 18, report((56, 58)))[0])
        self.assertNotIn('1日 ', self.send(25, 18, report(), groups='金融:600016,601398,000001')[0])

    def test_twenty_sessions_across_artifact_restore_and_sparse_runs(self):
        day = sessions('cn', date(2026, 12, 25))[-21]
        when = datetime(day.year, day.month, day.day, 18, tzinfo=BJ)
        ed = Edition(when, self.path, lambda c: [])
        dashboard_email_bodies(report((40, 35, 45)), GROUPS, ed)
        ed.record(when)
        blob = io.BytesIO()
        with ZipFile(blob, 'w') as zipfile:
            zipfile.write(self.path, 'journal.json')
        self.path = self.path.parent / 'restored.json'
        run = dict(id=1, head_branch='main', head_repository_id=1, repository_id=1)
        artifact = dict(workflow_run=run, expired=False, id=12, created_at='2026-11-27')
        foreign = dict(artifact, workflow_run=dict(run, head_repository_id=2), created_at='2026-12-01')
        details = dict(event='workflow_dispatch', path='.github/workflows/00-daily-analysis.yml')
        with patch('scripts.restore_digest.api', side_effect=[json.dumps({'artifacts': [foreign, artifact]}),
                                                              json.dumps(details), blob.getvalue()]):
            restore(self.path)
        plain, _ = self.send(25, 18, report())
        self.assertIn('20日 +16', plain)
        self.assertNotRegex(plain, r'\b[15]日 [+-]')

    def test_only_a_verified_preopen_edition_can_be_a_plan(self):
        self.send(25, 8, report())
        self.assertNotIn('早报核对', self.send(25, 13, report(), {'601398': [bar('2026-12-25')]})[0])

    def test_rebased_previous_close_does_not_trigger_a_review(self):
        self.send(25, 8, report(), {'601398': [bar('2026-12-24')]})
        rows = [bar('2026-12-25'), dict(bar('2026-12-24'), close=8.85)]
        self.assertNotIn('早报核对', self.send(25, 18, report(), {'601398': rows})[0])

    @patch('smtplib.SMTP_SSL')
    def test_archive_is_scoped_to_successful_aggregate_email(self, smtp):
        cfg = SimpleNamespace(email_sender='a@qq.com', email_password='p', email_receivers=[], email_sectors=GROUPS)
        when = datetime(2026, 12, 25, 8, tzinfo=BJ)
        with patch.object(Edition, 'current', return_value=Edition(when, self.path, lambda code: [])):
            smtp.return_value.send_message.return_value = {'a@qq.com': (550, 'refused')}
            EmailSender(cfg).send_to_email(report())
            self.assertFalse(self.path.exists())
            smtp.return_value.send_message.return_value = {}
            cfg.stock_email_groups = [(['600016'], ['a@qq.com'])]
            EmailSender(cfg).send_to_email(report())
            self.assertFalse(self.path.exists())
            cfg.stock_email_groups = []
            EmailSender(cfg).send_to_email(report())
            self.assertIn('2026-12-25早报', json.loads(self.path.read_text('utf-8')))

    def test_us_evening_pairs_with_next_morning_not_christmas(self):
        data = report((50, 51, 52, 53, 54))
        self.send(24, 18, data)
        bars = {'NVDA': [bar('2026-12-24')]}
        self.assertIn('收盘高于8.88美元', self.send(25, 8, data, bars)[0])
        self.assertNotIn('收盘高于8.88美元', self.send(26, 8, data, bars)[0])
        self.assertIn('周复盘', self.send(26, 18, data)[0])
        self.assertIn('下周', self.send(27, 18, data)[0])

    def test_distinct_analysis_tasks_only_when_enabled(self):
        with patch.dict('os.environ', {}, clear=True):
            self.assertEqual(edition_prompt('601398'), '')
        with patch.dict('os.environ', {'DSA_EDITION': '2026-12-25T07:45:00+08:00'}):
            self.assertIn('盘前', edition_prompt('601398'))
            self.assertIn('隔夜', edition_prompt('AAPL'))
        with patch.dict('os.environ', {'DSA_EDITION': '2026-12-25T18:07:00+08:00'}):
            self.assertIn('收盘', edition_prompt('601398'))
            self.assertIn('休市', edition_prompt('AAPL'))

    def test_2027_exchange_closures_do_not_increment_lags(self):
        self.assertEqual(sessions('cn', date(2027, 1, 4))[-2:], (date(2026, 12, 31), date(2027, 1, 4)))
        self.assertEqual(sessions('cn', date(2027, 2, 15))[-2:], (date(2027, 2, 4), date(2027, 2, 15)))
