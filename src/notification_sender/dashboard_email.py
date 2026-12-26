"""Render the Chinese dashboard's validated levels and matching evidence for email."""
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from itertools import groupby
from statistics import median

from data_provider.base import _is_etf_code, normalize_stock_code
from src.formatters import markdown_to_html_document


_ROW = re.compile(r'^\S+ \*\*(.+)\(([^()]+)\)\*\*: ([^|\n]+) \| 评分 (\d+) \| (.*)$', re.M)
_DETAIL = re.compile(r'^## \S+ (.+) \(([^()]+)\)$', re.M)
_PRICE = re.compile(r'(?<![\d.,-])([0-9]{1,12}(?:\.[0-9]{1,8})?)(美元|港元|日元|韩元|新台币|澳元|元)')
_RISK = {'减仓', '卖出', '预警', '回避'}
_COUNTS = ('卖出', '减仓', '预警', '回避', '买入', '加仓', '持有', '观望', '仅趋势')
_MISSING = re.compile(r'检索|搜索|数据缺失|暂无|未提供|未发现|无法|未返回|未核实|未经|传闻|待核|未证实|不等于|N/A|None|未核验|未确认消息')


def _fields(section: str) -> dict[str, str]:
    fields = {}
    for line in section.splitlines():
        if line == '---' or line.startswith('## '):
            break
        if line.startswith('| 非交易日观察 |'):
            fields['时段'] = '休市'
        if line.startswith('💡 *'):
            fields['量价说明'] = line.strip('💡 *')
        level = re.fullmatch(r'\| (MA5|MA10|MA20|支撑位) \| (\d{1,12}(?:\.\d{1,8})?) \|', line)
        if level:
            fields[level[1]] = level[2]
        match = re.fullmatch(r'\| [^|]*?\*\*(空仓者|持仓者)\*\* \| (.*?) \|', line)
        if not match:
            match = re.fullmatch(r'\*\*(?:\S+ )?([^*]+)\*\*:\s*(.*)', line)
        if match:
            fields[match[1]] = match[2].split(' | ')[0].strip()
    return fields


def _money(match: re.Match) -> str:
    number, unit = match.groups()
    return f'{Decimal(number):,f}{unit}'


def _watch(part: str, plan: str) -> str:
    """Enrich each level separately. A condition for another price is not transferable."""
    price = _PRICE.search(part)
    if not price:
        return ''
    level = price[0]
    # Permit 2.87 in prose for a validated ETF level of 2.870, retaining display precision.
    for source in _PRICE.finditer(plan):
        if source[2] != price[2] or Decimal(source[1]) != Decimal(price[1]):
            continue
        left = re.split(r'[。；，]', plan[:source.start()])[-1]
        right = plan[source.end():].split('。')[0]
        right = _PRICE.split(right, maxsplit=1)[0]
        if part.startswith('回踩'):
            if '缩量回踩' in left or re.search(r'支撑[；，]若缩量回踩|回踩.{0,6}缩量企稳', right):
                close = '收盘站稳' if '收盘' in right else '企稳'
                return f'{level}看缩量回踩后能否{close}'
        elif part.startswith('站上'):
            if re.search(r'放量(?:有效)?突破$', left):
                close = '并收盘站稳' if '收盘站稳' in right else ''
                return f'{level}看能否放量突破{close}' if '收盘' not in left else f'{level}看收盘能否放量突破'
            if re.search(r'放量收于$', left):
                return f'看能否放量收在{level}上方'
            if re.search(r'放量(?:站稳|站上|收复)$', left):
                close = '收盘' if '收盘' in left else ''
                return f'{level}看能否{close}放量{left[-2:]}'
            if re.search(r'收盘.*(?:站上|站回).*$', left):
                volume = '，量价能否改善' if '量价改善' in right else '，成交量能否改善' if '成交量' in right else ''
                return f'{level}看收盘能否站上{volume}'
    if part.startswith('回踩'):
        return f'{level}看回踩能否企稳'
    if part.startswith('站上'):
        return f'{level}看能否站上'
    return part


def _reason(fields: dict[str, str], action: str, trend: str) -> str:
    """Keep complete evidence, not orders, search boilerplate or unverified price claims."""
    def usable(text: str) -> bool:
        return bool(text and len(text) <= 100 and not _MISSING.search(text) and not re.search(
            r'买入|卖出|加仓|减仓|入场|建仓|再评估|触价|https?://|\d\s*(?:[美港日韩澳]元|新台币|元)|[$￥¥]|'
            r'(?:支撑|压力|目标价|报价|现价|跌破|突破|止损|回踩|站上)(?:位|价)?[在为：:约 ]*\d+(?:\.\d+)?(?![\d.日%])', text))

    reasons = []
    for key in ('最新动态', '业绩预期', '舆情情绪'):
        text = fields.get(key, '')
        if (usable(text) and re.search(r'\d{1,2}月\d{1,2}日|\d{4}[-/]\d{1,2}[-/]\d{1,2}', text)
                and re.search(r'公告|披露|发布|报道|财报|交易所|监管|政策|据.{2,12}报', text)
                and not re.search(r'无符合|没有符合|未包含|不能确认|无可核验|无有效|未获得|无新增|未找到', text)):
            reasons.append(('市场解读：' if key == '舆情情绪' else '') + text)
            break

    alignment = fields.get('均线排列', '')
    volume = re.fullmatch(r'量比 (\d+(?:\.\d+)?) \((缩量|放量|平量)\)', fields.get('成交量', ''))
    bull, bear = fields.get('最强看多信号', ''), fields.get('最强看空信号', '')
    signal = bull if action in ('买入', '加仓') else bear
    # A distance or another technical level is not a trading price. Keep the explanation.
    signal = re.sub(r'^参考价距[^，]+，但', '', signal)
    signal = re.sub(r'\d+(?:\.\d+)?(?:[—至]\d+(?:\.\d+)?)?(?:[美港日韩澳]元|新台币|元)'
                    r'(?=(?:关键|阶段|通道)?(?:压力|支撑|上沿|下沿)|已被跌破)', '', signal)
    if action in ('减仓', '卖出') and usable(signal):
        move = re.search(r'股价下跌(\d+(?:\.\d+)?%)并收近当日低点', fields.get('量价说明', ''))
        if move and move[1] not in signal:
            signal = f'下跌{move[1]}，收在当日低点附近；{signal}'
    if trend == '偏多' and action not in _RISK and re.search(r'收盘价?位于三条均线上方', alignment):
        signal = '收盘站在5日、10日和20日均线上方'
        if volume:
            if volume[2] == '缩量':
                signal += f'，但量比只有{volume[1]}，量能偏弱'
            else:
                signal += f'，量比{volume[1]}（{volume[2]}）'
    if not usable(signal):
        signal = next((s for s in (alignment, bull if trend == '偏多' else '') if usable(s)), '')
    if not signal and volume:
        signal = f'量比{volume[1]}，{volume[2]}'
    if signal and signal not in reasons:
        signal = re.sub('MA5[<＜]MA10[<＜]MA20的空头排列', '均线的空头排列', signal)
        signal = re.sub('MA5[<＜]MA10[<＜]MA20空头排列', '5日、10日、20日均线呈空头排列', signal)
        signal = re.sub(r'MA(5|10|20)(?!\d)', r'\1日均线', signal)
        reasons.append(signal.replace('OBV', '能量潮').replace('ATR', '波动率'))
    return ''.join(s.rstrip('。；') + '。' for s in reasons)


@dataclass
class _Card:
    name: str
    code: str
    action: str
    score: int
    trend: str
    status: str
    instruction: str
    label: str
    reason: str
    extra: str
    levels: tuple = ()
    notes: tuple = ()
    alert: str = ''
    ma_condition: bool = False
    plans: tuple = ()

    @property
    def short_name(self) -> str:
        return self.code if re.fullmatch(r'[A-Za-z][A-Za-z.\-]*', self.code) else self.name

    def render(self, html: bool, prefix: str = '') -> str:
        title = f'{prefix}{self.name}（{self.code}）'
        lines = (*self.notes, (self.label, self.instruction), ('持仓预警', self.alert), ('为什么', self.reason))
        if html:
            parts = [f'<strong style="font-size:16px">{escape(title)}<wbr>'
                     f'<span style="display:inline-block;max-width:100%">｜{escape(self.status)}</span></strong>']
            parts.extend(f'<strong>{caption}：</strong>{_highlight(text)}' for caption, text in lines if text)
            style = 'padding:10px 0;border-bottom:1px solid #dfe2e5;font-size:15px;line-height:1.6;overflow-wrap:anywhere'
            body = f'<div style="{style}">' + '<br>'.join(parts) + '</div>'
        else:
            parts = [f'{title}｜{self.status}']
            parts.extend(f'{caption}：{text}' for caption, text in lines if text)
            body = '\n'.join(parts)
        return body + ('\n\n' + self.extra if self.extra else '')


def _highlight(text: str) -> str:
    return re.sub(r'[0-9,]+(?:\.[0-9]+)?(?:[美港日韩澳]元|新台币|元)',
                  r'<span style="white-space:nowrap"><strong>\g<0></strong></span>', escape(text))


def _summary(name: str, code: str, action: str, score: int, tail: str, fields: dict[str, str], extra: str) -> _Card:
    trend, _, prices = tail.partition(' — ')[0].partition(' | 价位：')
    if not trend or trend in ('N/A', '数据缺失，无法判断') or re.search(r'\d', trend):
        trend = '趋势待确认'
    trend = {'看多': '偏多', '看空': '偏空'}.get(trend, trend)
    status, label, instruction = trend, '看什么', ''
    levels = {m[0] for m in _PRICE.finditer(prices)}
    if levels:
        status = f'{action} · {trend}'
        plan = fields.get('空仓者', '')
        instruction = '；'.join(filter(None, (_watch(part, plan) for part in prices.split(' · '))))
        if fields.get('时段') == '休市':
            instruction = '复市后，' + instruction
        if action in ('减仓', '卖出'):
            status = f'持仓准备{action}'
            if re.match(r'(?:当前|暂时|暂)?不(?:入场|买|建仓)|保持空仓', plan):
                status += ' · 空仓不买'
            holder = re.sub(r'^盘后制定[^。]*预案，不下单。', '', fields.get('持仓者', ''))
            if (action in holder and len(holder) <= 130 and not re.search(r'再评估|触价|https?://', holder)
                    and {m[0] for m in _PRICE.finditer(holder)} == levels):
                instruction = holder.replace('下一交易日复核：若', '下一交易日若')
                instruction = re.sub(r'则暂停(?:按破位)?减仓，复核收盘和资金方向，但不据此加仓。?$', '暂停减仓', instruction)
                label = '怎么做'
        instruction = _PRICE.sub(_money, instruction).rstrip('。') + '。'

    name = name.replace(r'\*', '*').replace(r'\_', '_')
    unit = '美元' if code.isalpha() else '元'
    observations = tuple((part[:match.start()], match[1], match[2]) for part in prices.split(' · ')
                         if (match := _PRICE.search(part)) and match[2] == unit and Decimal(match[1]) > 0
                         and part[:match.start()] in ('站上', '回踩', '反弹看', '跌破', '止损参考', '目标参考', '候选买点'))
    card = _Card(name, code, action, score, trend, status, instruction, label, _reason(fields, action, trend), extra,
                 observations)
    card.plans = (fields.get('空仓者', ''), fields.get('持仓者', ''))
    if observations:
        plan = fields.get('空仓者', '')
        card.ma_condition = bool(re.search(r'(?:需|且|待|形成|等)[^。；]{0,12}MA5\s*[>＞]\s*MA10\s*[>＞]\s*MA20', plan))
        # Only a literal warning corroborated by the same instrument's support/MA is eligible.
        match = re.search(r'(?:盘中)?跌破(\d{1,12}(?:\.\d{1,8})?)(美元|元)(?:先|触发|则|短线|发出){0,2}预警',
                          fields.get('持仓者', ''))
        if match and match[2] == unit and Decimal(match[1]) > 0:
            price = Decimal(match[1])
            digits = max(3 if _is_etf_code(code) else 2, -price.as_tuple().exponent)
            tick = Decimal(1).scaleb(-digits)
            if any(Decimal(fields[k]).quantize(tick, rounding=ROUND_HALF_UP) == price
                   for k in ('支撑位', 'MA5', 'MA10', 'MA20') if k in fields):
                card.alert = f'跌破{price:.{digits}f}{unit}'
    return card


def _sector_map(spec: str) -> dict[str, str]:
    result = {}
    for group in re.split(r'[;；\n]', spec):
        label, _, codes = group.replace('：', ':').partition(':')
        label = label.strip()
        if not label:
            continue
        for code in re.split(r'[,，]', codes):
            if code.strip():
                result.setdefault(normalize_stock_code(code.upper()), label)
    return result


def _breadth(cards: list[_Card]) -> str:
    directions = Counter({'偏多': 0, '震荡': 0, '偏空': 0, '待确认': 0})
    for card in cards:
        trend = {'强烈看多': '偏多', '强烈看空': '偏空'}.get(card.trend, card.trend)
        directions[trend if trend in directions else '待确认'] += 1
    return '、'.join(f'{n} 只{"均" if n == len(cards) else ""}{label}' for label, n in directions.items() if n)


def _sector_view(cards: list[_Card], sectors: dict[str, str], html: bool, edition=None) -> str:
    """One compact score index, then one full card per report row, never per configured code."""
    ranked = sorted(cards, key=lambda c: -c.score)
    grouped = defaultdict(list)
    singles, funds, others = [], [], []
    for card in ranked:
        code = normalize_stock_code(card.code.upper())
        label = sectors.get(code, '')
        if label.upper() == 'ETF' or _is_etf_code(code):
            funds.append(card)
        elif label:
            grouped[label].append(card)
        else:
            others.append(card)

    blocks = []
    for card in ranked:
        if card.action in _RISK and card.instruction:
            risk = f'风险先看｜{card.short_name} · {card.status}。{card.instruction}'
            blocks.append(f'<div style="padding:9px;border-left:3px solid #a34522;background:#fff4ec;'
                          f'color:#713015">{_highlight(risk)}</div>' if html else risk)

    if edition:
        for title, lines in edition.sections:
            blocks.append(f'<h3>{escape(title)}</h3>' if html else title)
            blocks.append('<div>' + '<br>'.join(map(_highlight, lines)) + '</div>' if html else '\n'.join(lines))
    rank_title = '自选评分榜' + (' · 括号为较上一交易日同版分差' if edition and edition.deltas else '')
    blocks.append(f'<h3>{rank_title}</h3>' if html else rank_title)
    scores = []
    for score, tied in groupby(ranked, key=lambda c: c.score):
        labels = [c.short_name + (edition.deltas.get(normalize_stock_code(c.code), '') if edition else '') for c in tied]
        names = '、'.join(labels)
        if html:
            names = ('、'.join(f'<span style="display:inline-block;max-width:100%">{escape(label)}</span>' for label in labels)
                     if edition else escape(names))
        scores.append(f'<span style="display:inline-block;max-width:100%;margin:0 12px 4px 0;overflow-wrap:anywhere">'
                      f'<strong>{score}分</strong> {names}</span>' if html else f'{score}分 {names}')
    blocks.append('<div>' + ''.join(scores) + '</div>' if html else '\n'.join(scores))

    comparisons = []
    for label, members in grouped.items():
        unique = {normalize_stock_code(c.code.upper()) for c in members}
        if len(unique) < 2 or len(unique) != len(members):
            singles.extend((label, c) for c in members)
        else:
            comparisons.append((median(c.score for c in members), label, members))

    def heading(title: str) -> str:
        if not html:
            return title
        return (f'<div style="margin-top:14px;padding:8px 10px;background:#edf4fa;color:#183f5d;'
                f'overflow-wrap:anywhere"><strong style="font-size:16px">{escape(title)}</strong></div>')

    if comparisons:
        comparisons.sort(key=lambda group: -group[0])
        title = '板块对比 · 本期自选股评分中位数'
        blocks.append(f'<h3>{title}</h3>' if html else title)
        overview = []
        for mid, label, members in comparisons:
            breadth = _breadth(members)
            change = edition.trends.get(label) if edition else None
            suffix = ('<br>' + escape(change) if html else '\n' + change) if change else ''
            overview.append(f'<div style="padding:4px 0;border-bottom:1px solid #e4eaf0;overflow-wrap:anywhere">'
                            f'<strong style="display:inline-block;min-width:3.8em;color:#19557f">{mid:g}分</strong>'
                            f'<strong>{escape(label)}</strong> · {escape(breadth)}{suffix}</div>' if html else
                            f'{mid:g}分 {label} · {breadth}{suffix}')
        blocks.append('\n\n'.join(overview) if html else '\n'.join(overview))
        blocks.append('<h3>组内比较</h3>' if html else '组内比较')
    for _, label, members in comparisons:
        spread = members[0].score - members[-1].score
        blocks.append(heading(f'{label}｜' + (f'首尾相差 {spread} 分' if spread else '同分')))
        blocks.extend(c.render(html, f'{c.score}分 · ') for c in members)
    if singles:
        blocks.append(heading('单股跟踪'))
        for label, card in sorted(singles, key=lambda item: -item[1].score):
            blocks.append(card.render(html, f'{label} · {card.score}分 · '))
    for title, members in (('ETF', funds), ('未分组', others)):
        if members:
            blocks.append(heading(title))
            blocks.extend(c.render(html, f'{c.score}分 · ') for c in members)
    return '\n\n'.join(blocks)


def dashboard_email_bodies(content: str, sector_spec: str = '', edition=None) -> tuple[str, str]:
    """Match before sorting; keep per-stock disclosures with their row and details verbatim."""
    header, marker, body = content.partition('## 📊 分析结果摘要\n')
    head, divider, details = body.partition('\n---\n')
    rows = list(_ROW.finditer(head))
    if not marker or not rows:
        return content, markdown_to_html_document(content)
    sections = defaultdict(deque)
    for match in _DETAIL.finditer(details):
        end = details.find('\n---', match.end())
        sections[match.groups()].append(_fields(details[match.end():end if end >= 0 else None]))
    blocks = []
    for index, row in enumerate(rows):
        name, code, action, score, tail = row.groups()
        targets = sections[name, code]
        end = rows[index + 1].start() if index + 1 < len(rows) else len(head)
        extra = head[row.end():end].strip()
        blocks.append(_summary(name, code, action, int(score), tail, targets.popleft() if targets else {}, extra))
    sectors = _sector_map(sector_spec) if isinstance(sector_spec, str) else {}
    if sectors and edition:
        for block in blocks:
            if block.alert:
                warning = ('跌破',) + _PRICE.search(block.alert).groups()
                if warning not in block.levels:
                    block.levels += (warning,)
            if block.ma_condition:
                block.instruction = block.instruction.rstrip('。') + '；空仓另看5、10、20日均线能否形成多头排列。'
        edition.prepare(sorted(blocks, key=lambda c: -c.score), sectors)
        header = re.sub(r'^# [^\n]+', '# ' + edition.title, header, count=1)
        for block in blocks:
            block.notes = tuple(edition.notes.get(normalize_stock_code(block.code), ()))
    else:
        for block in blocks:
            block.alert = ''
    if not sectors:
        blocks.sort(key=lambda b: 0 if b.action in _RISK else 1 if b.action in ('买入', '加仓') else 2)
    counts = Counter(block.action for block in blocks)
    totals = re.search(r'^> 共分析 \*\*(\d+)\*\* 只股票 \| .*$', header, re.M)
    if totals and int(totals[1]) == len(rows) and counts.keys() <= set(_COUNTS):
        labels = {'减仓': '减仓预案'}
        breakdown = ' · '.join(f'{labels.get(key, key)} {counts[key]}' for key in _COUNTS if counts[key])
        header = header[:totals.start()] + f'> 共分析 **{len(rows)}** 只股票｜{breakdown}' + header[totals.end():]

    def render(html: bool) -> str:
        summary = _sector_view(blocks, sectors, html, edition) if sectors else '\n\n'.join(b.render(html) for b in blocks)
        return header + marker + head[:rows[0].start()] + summary + '\n' + divider + details

    return render(False), markdown_to_html_document(render(True))
