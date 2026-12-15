"""Bounded, conservative UI fallback, not an Anthropic waiting/answer protocol.

The menu spelling is an observed caller fixture, not a documented stable wire
format. Structured agentWait/inbox evidence remains authoritative. Only hashes
leave this parser; no source text is persisted or delivered as instructions.
"""
import hashlib
import json
import re

CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
OPTION = re.compile(r'^\s*(?:[❯❱●◯]\s*)?([1-5])[.)]?\s+(.+?)\s*$')
FREE = re.compile(r'^Type something(?:[.…]+)?$', re.I)
FOOTER = re.compile(r'^(?:Enter to (?:select|confirm|submit)|Esc to (?:cancel|exit)|Tab to |Use (?:arrow|↑)|[↑↓←→]).*$', re.I)
HISTORY = re.compile(r'(?i)(?:^|\b)(?:example|documentation|historical menu|previous menu|earlier menu|transcript|пример|историческое меню)\s*:')


def question_menu(text):
    """Recognize a complete menu at the observation's tail, never an old block.

    Two-to-four contiguous numbered choices plus the observed free-text row,
    with a tool marker, recommendation or visible selector affordance. A footer
    may follow; arbitrary following activity, quotes and code fences may not.
    Returns an observation fingerprint, not proof Claude is currently waiting.
    """
    text = str(text or '')
    # Avoid parsing partial old prefixes or arbitrarily large terminal tails.
    tail = OSC.sub('', CSI.sub('', text[-8192:]))
    lines = [line.rstrip() for line in tail.splitlines()[-64:]]
    while lines and not lines[-1].strip(): lines.pop()
    while lines and FOOTER.fullmatch(lines[-1].strip()): lines.pop()
    if not lines: return None
    # Normalize an observed tool prefix on the same line, not prose mentioning it.
    lines[-1:] = re.sub(r'^\s*(?:[●⏺]\s*)?AskUserQuestion\s*:?\s+(?=[1-5][.)]?\s)', 'AskUserQuestion\n', lines[-1]).splitlines()
    # The supplied compact observation is also accepted, only as an entire line.
    if re.search(r',\s+[2-5][.)]?\s+', lines[-1]):
        lines[-1:] = re.split(r',\s+(?=[2-5][.)]?\s+)', lines[-1])
    end = len(lines)
    final = OPTION.fullmatch(lines[-1])
    if not final or not FREE.fullmatch(final[2]): return None
    n = int(final[1])
    if not 3 <= n <= 5: return None
    start = end - n
    if start < 0: return None
    options = []
    for index, line in enumerate(lines[start:end], 1):
        match = OPTION.fullmatch(line)
        if not match or int(match[1]) != index: return None
        options.append(' '.join(match[2].split()))
    prefix = lines[:start]
    # A code sample or quoted transcript is data, even if its last line is a menu.
    fenced = False
    for line in prefix:
        if line.strip().startswith(('```', '~~~')): fenced = not fenced
    context = prefix
    if fenced or any(HISTORY.search(line) or (not line.rstrip().endswith('?') and re.search(r'(?i)\b(?:previous|historical|earlier|old|answered) (?:menu|question)\b|\bmenu (?:shown )?earlier\b', line)) for line in context): return None
    if any(line.lstrip().startswith(('>', '|', '`', '"', "'")) for line in lines[start:end]): return None
    marker = any(re.fullmatch(r'\s*(?:[●⏺]\s*)?AskUserQuestion\s*:?\s*', line) for line in context)
    if not (marker or any('(Recommended)' in label for label in options)
            or any(re.match(r'\s*[❯❱●◯]', line) for line in lines[start:end])):
        return None
    question = next((line.strip() for line in reversed(context)
                     if line.strip() and not re.fullmatch(r'\s*(?:[●⏺]\s*)?AskUserQuestion\s*:?\s*', line)), '')
    canonical = json.dumps([question, options], ensure_ascii=False, separators=(',', ':')).encode()
    return {'fingerprint': hashlib.sha256(canonical).hexdigest(), 'choices': n - 1}


def menu_repaint(text):
    """A partial selector repaint may retain an already observed question."""
    lines = OSC.sub('', CSI.sub('', str(text or '')[-8192:])).splitlines()
    visible = [line for line in lines if line.strip()]
    return bool(visible) and all(OPTION.fullmatch(line) or FOOTER.fullmatch(line.strip()) for line in visible)
