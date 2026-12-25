"""Render the Chinese dashboard's validated levels and matching evidence for email."""
import re
from collections import Counter, defaultdict, deque
from decimal import Decimal
from html import escape

from src.formatters import markdown_to_html_document


_ROW = re.compile(r'^\S+ \*\*(.+)\(([^()]+)\)\*\*: ([^|]+) \| 评分 \d+ \| (.*)$', re.M)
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


def _summary(name: str, code: str, action: str, tail: str, fields: dict[str, str]) -> tuple[str, str, str]:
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
    title = f'{name}（{code}）'
    reason = _reason(fields, action, trend)
    plain = [f'{title}｜{status}']
    html = [f'<strong style="font-size:16px">{escape(title)}<wbr>'
            f'<span style="display:inline-block;max-width:100%">｜{escape(status)}</span></strong>']
    for caption, text in ((label, instruction), ('为什么', reason)):
        if not text:
            continue
        plain.append(f'{caption}：{text}')
        value = re.sub(r'[0-9,]+(?:\.[0-9]+)?(?:[美港日韩澳]元|新台币|元)',
                       r'<span style="white-space:nowrap"><strong>\g<0></strong></span>', escape(text))
        html.append(f'<strong>{caption}：</strong>{value}')
    style = 'padding:10px 0;border-bottom:1px solid #dfe2e5;font-size:15px;line-height:1.6;overflow-wrap:anywhere'
    return action, '\n'.join(plain), f'<div style="{style}">' + '<br>'.join(html) + '</div>'


def dashboard_email_bodies(content: str) -> tuple[str, str]:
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
        name, code, action, tail = row.groups()
        targets = sections[name, code]
        category, plain, html = _summary(name, code, action, tail, targets.popleft() if targets else {})
        end = rows[index + 1].start() if index + 1 < len(rows) else len(head)
        extra = head[row.end():end].strip()
        blocks.append((category, plain, html, extra))
    blocks.sort(key=lambda b: 0 if b[0] in _RISK else 1 if b[0] in ('买入', '加仓') else 2)
    counts = Counter(block[0] for block in blocks)
    totals = re.search(r'^> 共分析 \*\*(\d+)\*\* 只股票 \| .*$', header, re.M)
    if totals and int(totals[1]) == len(rows) and counts.keys() <= set(_COUNTS):
        labels = {'减仓': '减仓预案'}
        breakdown = ' · '.join(f'{labels.get(key, key)} {counts[key]}' for key in _COUNTS if counts[key])
        header = header[:totals.start()] + f'> 共分析 **{len(rows)}** 只股票｜{breakdown}' + header[totals.end():]

    def render(column: int) -> str:
        summary = '\n\n'.join(block[column] + ('\n\n' + block[3] if block[3] else '') for block in blocks)
        return header + marker + head[:rows[0].start()] + summary + '\n' + divider + details

    return render(1), markdown_to_html_document(render(2))
