"""Opt-in Chinese watchlist editions. Only accepted mail can become a baseline."""
import json
import logging
import math
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from data_provider.base import normalize_stock_code, _is_etf_code
from src.core.trading_calendar import get_market_for_stock, get_trading_dates

logger = logging.getLogger(__name__)
BJ = timezone(timedelta(hours=8))
JOURNAL = Path('data/digest/journal.json')
MARKETS = {'cn': 'A股', 'us': '美股'}
BENCHMARKS = {'cn': ('sh000300', '沪深300', '腾讯财经'), 'us': ('^IXIC', '纳斯达克综合', 'Yahoo Finance')}


@lru_cache(maxsize=32)
def sessions(market, day):
    # An unavailable exchange calendar must never silently become a weekday list.
    dates = get_trading_dates(market, day - timedelta(days=75), day)
    return tuple(d.date() for d in dates) if dates is not None else ()


def _target(when, market):
    # In the Beijing morning, yesterday's US regular session has just ended.
    return when.date() - timedelta(days=int(market == 'us' and when.hour < 12))


def _task(when, market):
    morning = when.hour < 12
    day = _target(when, market)
    dates = sessions(market, day)
    if not dates:
        return '仅按市场阶段和有日期的证据整理观察事项'
    if dates[-1] != day:
        return '休市：注明最近收盘日，只跟踪新增事件及复市观察条件'
    if market == 'cn':
        return '盘前计划：隔夜变化、今日风险与机会' if morning else '收盘复盘：当日量价、日间事件及下个交易日条件'
    return '隔夜收盘复盘：实际表现及盘后消息' if morning else '今晚盘前计划：财报、宏观日程与风险条件'


def _title(when):
    morning = when.hour < 12
    return {5: ('周六早报｜本周回顾', '周六晚报｜周复盘'),
            6: ('周日早报｜政策公告', '周日晚报｜下周计划')}.get(
                when.weekday(), ('早报｜盘前与隔夜', '晚报｜复盘与前瞻'))[int(not morning)]


def _clock():
    value = os.getenv('DSA_EDITION')
    if value:
        return datetime.fromisoformat(value).astimezone(BJ)
    return None


def _history(path):
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))


def edition_prompt(code):
    when = _clock()
    if not when:
        return ''
    code = normalize_stock_code(code)
    market = get_market_for_stock(code)
    if market not in MARKETS:
        return ''
    task = _task(when, market)
    prior = ''
    try:
        history = _history(JOURNAL)
        for key in sorted(history, reverse=True):
            entry = history[key]
            if entry['sent'] >= when.isoformat() or code not in entry['items']:
                continue
            item = entry['items'][code]
            # Only numeric observations enter the model. The renderer, not the model,
            # checks the original plan. Never re-interpret old narrative as market data.
            levels = [p[1] + p[2] for p in item['levels']]
            if levels and when.date() - date.fromisoformat(key[:10]) <= timedelta(days=7):
                prior = f'上次{key[:10]}{key[10:]}原观察价：{"、".join(levels)}。说明延续或调整依据，不当作现价。'
            break
    except (OSError, ValueError, KeyError, TypeError):
        logger.exception('Digest history unavailable for %s', code)
    return (f'\n## 本期任务：{_title(when)}（北京时间{when.date()}）\n{MARKETS[market]}：{task}。{prior}'
            '在现有JSON内回答：最新动态写与本股直接相关的新增公告、行业政策、商品或外盘变化，注明来源、日期并区分推断。'
            '复盘仅用已完成交易日数据，写清量价及资金证据；计划区分持仓与空仓，列触发和失效条件。'
            '周末按本期主题写本周表现或下周已公布日程。不得补造事件、价格、交易或资金流。\n')


def _positive(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _bar(rows, day):
    matches = [r for r in rows if str(r.get('date')) == str(day)]
    if len(matches) != 1:
        return None
    row = matches[0]
    if (not row.get('data_source') or any(row.get(k) for k in ('is_estimated', 'is_partial_bar', 'fallback_from'))
            or not all(_positive(row.get(k)) for k in ('high', 'low', 'close', 'volume'))
            or not row['low'] <= row['close'] <= row['high']):
        return None
    return row


def benchmark_returns(market, days):
    """Exact exchange dates only. Index points do not enter stock scores."""
    try:
        symbol = BENCHMARKS[market][0]
        if market == 'cn':
            import requests
            response = requests.get('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get',
                                    params={'param': f'{symbol},day,,,10,qfq'}, timeout=5)
            response.raise_for_status()
            data = response.json()['data'][symbol]
            closes = {date.fromisoformat(row[0]): float(row[2]) for row in data.get('day') or data['qfqday']}
        else:
            import yfinance as yf
            frame = yf.Ticker(symbol).history(period='1mo', auto_adjust=False, timeout=5)
            closes = {t.date(): float(price) for t, price in frame['Close'].items()}
        if all(_positive(closes.get(day)) for day in days):
            return {days[-1]: (closes[days[-1]] / closes[days[-2]] - 1) * 100}
    except Exception as exc:
        logger.warning('No verified %s benchmark: %s', market, exc)
    return {}


def _rank(scores, code):
    score = scores[code]
    position = 1 + sum(v > score for v in scores.values())
    return ('并列' if list(scores.values()).count(score) > 1 else '') + f'第{position}'


def _review(item, row):
    """Resolve observable inequalities only. A daily range cannot confirm a fill or intraday sequence."""
    checks = []
    for verb, raw, unit in item['levels']:
        price = Decimal(raw)
        low, high, close = (Decimal(str(row[k])) for k in ('low', 'high', 'close'))
        if verb in ('站上', '反弹看', '目标参考'):
            state = ('收盘高于' if close > price else '盘中越过、收盘未高于' if high > price
                     else '最高触及' if high == price else '最高未到')
        elif verb in ('跌破', '止损参考'):
            state = '收盘低于' if close < price else '盘中曾低于' if low < price else '全天未跌破'
        else:
            state = '日内区间覆盖' if low <= price <= high else '全天高于' if low > price else '全天低于'
        checks.append(state + raw + unit)
    if not checks:
        return ''
    conditions = item['instruction']
    if '放量' in conditions and _positive(row.get('volume_multiple')):
        checks.append(f"成交量为前日{row['volume_multiple']:.2f}倍")
    if item.get('ma_condition') and all(_positive(row.get(k)) for k in ('ma5', 'ma10', 'ma20')):
        checks.append('均线多头已形成' if row['ma5'] > row['ma10'] > row['ma20'] else '均线多头未形成')
    return '；'.join(checks)


class Edition:
    def __init__(self, when, path, load_rows):
        self.when = when.astimezone(BJ)
        self.morning = self.when.hour < 12
        self.day = self.when.date()
        self.key = str(self.day) + ('早报' if self.morning else '晚报')
        self.title = f'{self.day} {_title(self.when)}'
        self.path = path
        self.load_rows = load_rows
        self.history = _history(path)
        self.items = {}
        self.notes = {}
        self.deltas = {}
        self.trends = {}
        self.sections = []

    @classmethod
    def current(cls):
        when = _clock()
        if not when:
            return None
        from src.storage import get_db
        return cls(when, JOURNAL, lambda code: [r.to_dict() for r in get_db().get_latest_data(code, days=12)])

    def record(self, accepted):
        if not self.items or self.key in self.history or self.when.hour not in (7, 8, 18, 19, 20):
            return
        self.history[self.key] = {'sent': accepted.astimezone(BJ).isoformat(), 'items': self.items}
        keep = str(self.day - timedelta(days=75))
        data = {k: v for k, v in self.history.items() if k[:10] >= keep}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        tmp.replace(self.path)

    def _previous(self, day, morning, market):
        report_day = day + timedelta(days=int(market == 'us' and morning))
        key = str(report_day) + ('早报' if morning else '晚报')
        entry = self.history.get(key)
        if not entry or entry['sent'] >= self.when.isoformat():
            return {}
        accepted = datetime.fromisoformat(entry['sent'])
        if accepted.date() != report_day or (accepted.hour < 12) != morning:
            return {}
        if morning == (market == 'cn'):
            local = accepted if market == 'cn' else accepted.astimezone(ZoneInfo('America/New_York'))
            if local.date() != day or (local.hour, local.minute) >= (9, 30):
                return {}
        return entry['items']

    def _trend(self, group, codes, market, dates):
        scores = {c: self.items[c]['score'] for c in codes}
        changes = []
        for lag in (1, 5, 20):
            if len(dates) <= lag:
                continue
            past = self._previous(dates[-1-lag], self.morning, market)
            old = {c: x['score'] for c, x in past.items() if x['group'] == group}
            if old.keys() != scores.keys():
                continue
            diff = median(scores.values()) - median(old.values())
            changes.append(f'{lag}日 {diff:+g}')
            if lag == 1:
                rises = sum(scores[c] > old[c] for c in codes)
                changes.append(f'{rises}/{len(codes)} 上调')
                for c in codes:
                    a, b = _rank(old, c), _rank(scores, c)
                    if a != b:
                        self.notes[c].append(('组内排名', f'{a}→{b}'))
        if changes:
            self.trends[group] = '评分变化：' + ' · '.join(changes)

    def prepare(self, cards, sectors):
        counts = Counter(normalize_stock_code(c.code) for c in cards)
        for card in cards:
            code = normalize_stock_code(card.code)
            if counts[code] != 1 or not 0 <= card.score <= 100:
                continue
            self.items[code] = dict(score=card.score, group=sectors.get(code, ''),
                                    instruction=card.instruction, status=card.status, levels=card.levels,
                                    alert=card.alert, ma_condition=card.ma_condition, reason=card.reason,
                                    no_position=card.plans[0], holding=card.plans[1])
            self.notes[code] = []
        for market in MARKETS:
            subset = {normalize_stock_code(c.code): c.short_name for c in cards
                      if normalize_stock_code(c.code) in self.items and get_market_for_stock(c.code) == market}
            if subset:
                self._market(market, subset, sectors)
        # Only promote a dated event already selected by the evidence filter. A
        # repeated observation is still available on the card, not in the headlines.
        events = []
        previous = next((self.history[k]['items'] for k in sorted(self.history, reverse=True)
                         if self.history[k]['sent'] < self.when.isoformat()), {})
        for card in cards:
            fact = card.reason.partition('。')[0]
            if not re.search('公告|披露|报道|财报|交易所|监管|政策', fact):
                continue
            stamp = re.search(r'(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})', fact)
            if not stamp:
                continue
            try:
                published = date(*map(int, stamp.groups()))
            except ValueError:
                continue
            old = previous.get(normalize_stock_code(card.code), {})
            if 0 <= (self.day - published).days <= 2 and fact not in old.get('reason', ''):
                events.append(card.short_name + '：' + fact + '。')
        if events:
            self.sections.append(('近期公告与行业动态', events[:3]))

    def _market(self, market, names, sectors):
        target = _target(self.when, market)
        dates = sessions(market, target)
        if len(dates) < 2:
            logger.warning('Missing exchange calendar: %s %s', market, target)
            return
        active = dates[-1] == target
        planning = self.morning == (market == 'cn')
        completed = dates[:-1] if planning and active else dates
        if len(completed) < 2:
            return
        as_of = completed[-1]
        after_close = self.when.hour >= (15 if market == 'cn' else 6)
        earlier = self._previous(target, not self.morning, market) if active and not planning and after_close else {}
        if active and not planning and not after_close:
            return
        previous = self._previous(dates[-2], self.morning, market) if active else {}
        moves, weekly, checks = {}, {}, []
        for code, name in names.items():
            if code in previous:
                change = self.items[code]['score'] - previous[code]['score']
                if change:
                    self.deltas[code] = f'({change:+d})'
            try:
                rows = self.load_rows(code)
            except Exception:
                logger.exception('Daily bars unavailable for %s', code)
                continue
            row = _bar(rows, as_of)
            if not row:
                continue
            self.items[code]['bar'] = {k: row[k] for k in ('close', 'low', 'high', 'volume', 'data_source')}
            self.items[code]['bar']['date'] = str(as_of)
            prev = _bar(rows, completed[-2])
            unit = '美元' if market == 'us' else '元'
            digits = 3 if _is_etf_code(code) else 2
            fact = f"{row['close']:,.{digits}f}{unit}"
            if prev and row['data_source'] == prev['data_source']:
                row['volume_multiple'] = row['volume'] / prev['volume']
                pct = row.get('pct_chg')
                computed = (row['close'] / prev['close'] - 1) * 100
                if isinstance(pct, (int, float)) and abs(pct - computed) <= 0.1:
                    moves[code] = pct
                    fact += f'（{pct:+.2f}%）'
            if not planning or not active:
                self.notes[code].append((f'{as_of:%m-%d}收盘', fact + f" · {row['data_source']}"))
            if self.day.weekday() >= 5 and len(completed) >= 6:
                start = _bar(rows, completed[-6])
                if start and start['data_source'] == row['data_source']:
                    weekly[code] = (row['close'] / start['close'] - 1) * 100
            if code in earlier:
                plan = earlier[code]
                # Rebased historical bars (splits, dividends) are not comparable
                # to a prior nominal level. Never reprice an archived threshold.
                anchor = plan.get('bar')
                if anchor and (not prev or anchor['date'] != str(completed[-2])
                               or not math.isclose(anchor['close'], prev['close'], abs_tol=0.0001)):
                    logger.warning('Skipped %s review: prior close or basis changed', code)
                    continue
                review = _review(plan, row)
                if review:
                    source = '早报' if market == 'cn' else '昨晚'
                    original = plan['instruction'] + ('持仓预警：' + plan['alert'] if plan.get('alert') else '')
                    self.notes[code].insert(0, (source + '原计划', original))
                    self.notes[code].insert(1, (source + '核对', review))
                    checks.append(code)
                    self.items[code]['review'] = review
                    self.items[code]['review_day'] = str(target)
        title = MARKETS[market] + '｜' + ('盘前计划' if planning else '收盘复盘')
        if not active:
            title = MARKETS[market] + '｜休市 · 复市观察'
        lines = []
        if moves:
            avg = median(moves.values())
            line = (f'{as_of:%m-%d} 收盘 · {len(moves)}/{len(names)} 只可比，'
                    f'{sum(v > 0 for v in moves.values())} 只上涨，涨跌幅中位数 {avg:+.2f}%')
            bench = benchmark_returns(market, completed[-2:]).get(as_of)
            if bench is not None:
                line += f'；{BENCHMARKS[market][1]} {bench:+.2f}%（{BENCHMARKS[market][2]}），相差 {avg-bench:+.2f} 个百分点'
            lines.append(line)
        if weekly:
            lines.append(f'{completed[-6]:%m-%d} 至 {as_of:%m-%d} · {len(weekly)} 只近5个交易日收盘价变化中位数 {median(weekly.values()):+.2f}%')
        if self.day.weekday() >= 5 and not self.morning:
            monday = str(self.day - timedelta(days=self.day.weekday()))
            reviews = [x['review'] for k, entry in self.history.items() if k[:10] >= monday
                       for code, x in entry['items'].items() if code in names and x.get('review_day', '') >= monday]
            if reviews:
                below = sum('收盘低于' in line for line in reviews)
                above = sum('收盘高于' in line for line in reviews)
                lines.append(f'本周核对 {len(reviews)} 份计划，{above} 份收在上方观察价之上，{below} 份收在风险线之下。')
        if checks:
            reviews = [self.items[c]['review'] for c in checks]
            risk = [names[c] for c in checks if '收盘低于' in self.items[c]['review']]
            above = sum('收盘高于' in r for r in reviews)
            source = '早报' if market == 'cn' else '昨晚'
            lines.append(f'{source}价位核对 {len(checks)} 只：{above} 只收在上方观察价之上，{len(risk)} 只收在风险线下。')
            if risk:
                lines.append('跌破风险线：' + '、'.join(risk))
        if (active and planning) or (not active and self.day.weekday() == 6 and not self.morning):
            candidates = [c for c in names if self.items[c]['levels'] and '准备减仓' not in self.items[c]['status']
                          and '准备卖出' not in self.items[c]['status']]
            candidates.sort(key=lambda c: not self.items[c]['status'].startswith(('买入', '加仓')))
            for c in candidates[:2]:
                item = self.items[c]
                lines.append(f"{names[c]} · {item['status']}：{item['instruction']}")
        if lines:
            self.sections.append((title, lines))
        for group in set(sectors.values()):
            codes = {c for c, label in sectors.items() if label == group}
            if group.upper() == 'ETF' or len(codes) < 2 or not codes <= names.keys() or any(_is_etf_code(c) for c in codes):
                continue
            if active:
                self._trend(group, codes, market, dates)
            if codes <= moves.keys() and (not planning or not active):
                actual = [moves[c] for c in codes]
                fact = f'{as_of:%m-%d} 收盘：{sum(v > 0 for v in actual)}/{len(actual)} 上涨 · 中位数 {median(actual):+.2f}%'
                self.trends[group] = '；'.join(filter(None, (self.trends.get(group), fact)))
