"""Command construction and isolation for one fresh, noninteractive review."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile

from exchange import SECRET
from submission import RUBRIC

HOME = Path.home()
MODELS = {
    'neon': ('agy', 'gemini-4-neon-xhigh', 'xhigh'),
    'astra': ('codex', 'gpt-6.3-astra', 'max'),
    'fable': ('claude', 'claude-fable-5-2', 'xhigh'),
    'opus': ('claude', 'claude-opus-5-6', 'xhigh'),
}
CAPS = [cap for _, cap in RUBRIC]
TEXT_FIELDS = ('strength', 'objection', 'test', 'revision')
ROUND_LIMIT = 40 * 60


class ReviewError(Exception):
    """Only fixed operational messages, never a raw provider response."""


class ReviewRefusal(ReviewError):
    def __init__(self):
        super().__init__('심사 응답 거절')


# Inspect the provider's termination markers even when the CLI exits nonzero.
# The Claude CLI can return subtype=success, is_error=true and stop_reason=refusal.
_REFUSAL_STATUS = re.compile(
    r'"(?:stop_?reason|finish_?reason|block_?reason|reason|type|code|status|error_?code)"\s*:\s*"'
    r'(?:refusal|refused|model_refusal|content_filter(?:ed)?|safety|blocked|blocklist|'
    r'prohibited_content|prompt_blocked|content_policy_violation|safety_policy_violation|recitation)"'
    r'|"refusal"\s*:\s*(?:true|"[^"]|\{)', re.I)
_REFUSAL_MESSAGE = re.compile(
    r'\b(?:refusal|model_refusal|content[ _-]filter(?:ed)?|(?:content|safety)[ _-]policy[ _-]violation)\b'
    r'|\b(?:model|assistant|request|response|prompt) (?:was |is |has )?refused\b'
    r'|(?:^|\n)\s*refused(?:\s|$)|\b(?:content|safety)[ _-]blocked\b'
    r'|\b(?:blocked|rejected) (?:by|due to|for) (?:the )?(?:safety|content|policy|usage policy)'
    r"|\bI (?:cannot|can’t|can't|am unable to) (?:assist|help|comply|fulfill|provide)\b"
    r'|심사 응답 거절|(?:정책|안전).{0,32}(?:거절|차단)|도와드릴 수 없', re.I)


def check_failure(text, *, failed=False):
    """Prefer an explicit refusal to a simultaneous transport or rate-limit error."""
    if _REFUSAL_STATUS.search(text) or (failed and _REFUSAL_MESSAGE.search(text)):
        raise ReviewRefusal()
    if failed and re.search(r'\b429\b|rate[ _-]limit', text, re.I):
        raise ReviewError('호출 한도')
    if failed:
        server=re.search(r'\b(?:HTTP(?:/[\d.]+)?|API error|status(?:_code)?)["\s:=]+(5\d\d)\b',text,re.I)
        if server:
            raise ReviewError(f'서버 오류 ({server[1]})')


def obj(props):
    return dict(type='object', properties=props, required=list(props), additionalProperties=False)


def schema(ids):
    review = obj({
        'scores': {'type': 'array', 'items': {'type': 'integer'},
                   'minItems': len(CAPS), 'maxItems': len(CAPS)},
        'strength': {'type': 'string'}, 'objection': {'type': 'string'},
        'test': {'type': 'string'}, 'fatal': {'type': 'boolean'},
        'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
        'revision': {'type': 'string'}
    })
    return obj({key: review for key in ids})


def validate_vote(v):
    # Every error below is safe to record. Never include an untrusted key or value.
    if type(v) != dict:
        raise ValueError('평가 객체 형식')
    required = {*TEXT_FIELDS, 'fatal', 'scores', 'confidence'}
    missing = required - set(v)
    if missing:
        raise ValueError('필수 항목 누락 ' + ', '.join(sorted(missing)))
    if set(v) - required:
        raise ValueError('허용되지 않은 추가 항목')
    if type(v['fatal']) != bool:
        raise ValueError('fatal 참·거짓 형식')
    if v['confidence'] not in ('high','medium','low'):
        raise ValueError('confidence 허용값 오류')
    scores = v['scores']
    if type(scores) != list or len(scores) != len(CAPS):
        raise ValueError('scores 항목 수 또는 배열 형식')
    for pos, (score, cap) in enumerate(zip(scores, CAPS), 1):
        if type(score) != int:
            raise ValueError(f'scores {pos}번 정수 형식')
        if not 0 <= score <= cap:
            raise ValueError(f'scores {pos}번 허용 범위 0~{cap}점 이탈')
    out = dict(v)
    for key in TEXT_FIELDS:
        value = v[key]
        if type(value) != str or not value.strip():
            raise ValueError(f'{key} 빈칸 또는 문자열 형식')
        if len(value) > 1400:
            raise ValueError(f'{key} 1400자 초과')
        value = ' '.join(value.split())
        # Preserve public identifiers. Do not circulate private links or operational data.
        value = re.sub(r'https?://doi\.org/', 'DOI ', value, flags=re.I)
        value = re.sub(r'https?://pubmed\.ncbi\.nlm\.nih\.gov/(\d+)/?', r'PMID \1', value, flags=re.I)
        value = re.sub(r'https?://\S+', '[링크 생략]', value, flags=re.I)
        if SECRET.search(value) or re.search('ag_toy|ag2_output_discover', value, re.I):
            raise ValueError(f'{key} 민감정보·익명성 검사 미통과')
        out[key] = value
    return out


def sandbox(name):
    """Separate working directory, no project, peer files, tmux socket or old session history."""
    cli, _, _ = MODELS[name]
    binary = (HOME/'.local/bin'/cli).resolve(strict=True)
    b = ['/usr/bin/bwrap','--die-with-parent','--unshare-pid','--ro-bind','/','/',
         '--dev','/dev','--proc','/proc','--tmpfs','/home','--tmpfs',str(HOME),
         '--tmpfs','/tmp','--dir','/tmp/packet','--dir',str(HOME/'.cache'),
         '--dir',str(HOME/'.config'),'--dir',str(HOME/'.local/share')]
    def bind(rel, writable=False):
        p=HOME/rel
        if p.exists():
            b.extend(['--bind' if writable else '--ro-bind',str(p),str(p)])
    if cli=='codex':
        b += ['--ro-bind',str(binary.parent),'/tmp/bin']
        bind('.codex/auth.json')
        bind('.codex/models_cache.json')
    else:
        b += ['--ro-bind',str(binary),'/tmp/bin/'+cli]
    if cli=='agy':
        bind('.gemini',True)
        bind('.config/antigravity',True)
        for app in ('antigravity-cli','antigravity'):
            for sub in ('conversations','brain','log','implicit','mcp','annotations','scratch','persistent_terminals','media_cas'):
                p=HOME/'.gemini'/app/sub
                if p.is_dir() and not p.is_symlink():
                    b += ['--tmpfs',str(p)]
    if cli=='claude':
        bind('.claude/.credentials.json')
        bind('.claude/settings.json')
        bind('.claude/remote-settings.json')
        bind('.claude/policy-limits.json')
    return b+['--chdir','/tmp/packet','--','/tmp/bin/'+cli]


def env_for(name):
    ok={'HOME','USER','LOGNAME','LANG','LC_ALL','TZ','TERM','SSL_CERT_FILE','SSL_CERT_DIR',
        'HTTPS_PROXY','HTTP_PROXY','NO_PROXY','https_proxy','http_proxy','no_proxy'}
    if MODELS[name][0]=='claude':
        ok.update(('ANTHROPIC_AUTH_TOKEN','ANTHROPIC_BASE_URL','ANTHROPIC_API_KEY',
                   'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST','CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY'))
    env={k:v for k,v in os.environ.items() if k in ok}
    env.update(HOME=str(HOME),PATH='/tmp/bin:/usr/local/bin:/usr/bin:/bin',LANG='C.UTF-8',
               TZ='Asia/Seoul',DISABLE_AUTOUPDATER='1',CLAUDE_CODE_AUTO_CONNECT_IDE='false',
               NO_COLOR='1',OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1')
    return env


def command(name, prompt, ids):
    cli, model, effort = MODELS[name]
    shape = json.dumps(schema(ids),separators=(',',':'))
    cmd=sandbox(name)
    if cli=='codex':
        opts=['--no-daemon','exec','--skip-git-repo-check','--ephemeral','--no-read-memories',
              '--ignore-user-config','--no-subagents','--sandbox','read-only','--web-search','live',
              '--model',model,'--effort',effort,'--output-schema','/tmp/review-shape.json','--color','never','-']
        body=prompt
    elif cli=='agy':
        opts=['--no-server','--model',model,'--effort',effort,'--disable-slash-commands',
              '--input-format','stream-json','--output-format','stream-json',
              '--print-timeout',str(ROUND_LIMIT)+'s','--json-schema',shape]
        body=json.dumps({'event':'user','message':{'content':prompt}},ensure_ascii=False)+'\n'
    else:
        opts=['--print','--no-session-persistence','--strict-mcp-config','--disable-slash-commands',
              '--permission-mode','dontAsk','--tools','WebSearch,WebFetch',
              '--allowedTools','WebSearch,WebFetch','--model',model,'--effort',effort,
              '--output-format','json','--json-schema',shape]
        body=prompt
    return cmd+opts, body.encode(), shape.encode()


def as_json(s):
    if type(s)==dict:
        return s
    if not isinstance(s,str):
        raise ValueError('not JSON')
    s=re.sub(r'\A\s*' + chr(96)*3 + r'(?:json)?\s*|\s*' + chr(96)*3 + r'\s*\Z','',s,flags=re.I)
    return json.loads(s)


def parse(name,raw):
    cli,model,_=MODELS[name]
    try:
        data=raw.decode('utf8')
    except UnicodeDecodeError:
        check_failure(raw.decode('utf8',errors='replace'),failed=True)
        raise ReviewError('심사 JSON 인코딩 오류') from None
    check_failure(data)
    try:
        if cli=='agy':
            finals=[]
            for line in data.splitlines():
                if not line.lstrip().startswith('{'):
                    continue
                event=json.loads(line)
                if event.get('event')=='result':
                    finals.append(event['result'])
            if len(finals)!=1:
                raise ValueError('no unique result')
            final=finals[0]
            if final.get('error') or final.get('status') in ('ERROR','CANCELLED','FAILED'):
                check_failure(json.dumps(final,ensure_ascii=False),failed=True)
                raise ReviewError('agy 응답 오류 또는 취소')
            return as_json(final.get('structured_output') or final.get('response'))
        if cli=='claude':
            final=json.loads(data)
            if final.get('is_error') or final.get('subtype','success')!='success':
                check_failure(data,failed=True)
                raise ReviewError('Claude Code 응답 오류')
            observed=final.get('modelUsage') or {}
            if observed and not any(m==model or m.startswith(model+'-') for m in observed):
                raise ReviewError('요청한 Claude 모델과 응답 모델 불일치')
            return as_json(final.get('structured_output') or final.get('result'))
        result=as_json(data)
        if isinstance(result,dict) and result.get('error'):
            check_failure(data,failed=True)
            raise ReviewError('Codex 응답 오류')
        return result
    except (ValueError,TypeError,AttributeError,KeyError):
        check_failure(data,failed=True)
        raise ReviewError('심사 JSON 형식 확인 필요') from None


def run(name,prompt,ids):
    cmd,body,shape=command(name,prompt,ids)
    with tempfile.TemporaryFile() as schema_tmp, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        schema_tmp.write(shape);schema_tmp.seek(0)
        fds=()
        if name=='astra':
            end=cmd.index('--chdir')
            cmd[end:end]=['--ro-bind-data',str(schema_tmp.fileno()),'/tmp/review-shape.json']
            fds=(schema_tmp.fileno(),)
        proc=subprocess.Popen(cmd,env=env_for(name),stdin=subprocess.PIPE,stdout=stdout,
                              stderr=stderr,pass_fds=fds,start_new_session=True)
        timed_out=False
        try:
            proc.communicate(input=body,timeout=ROUND_LIMIT)
        except subprocess.TimeoutExpired:
            try: os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError: pass
            proc.wait()
            timed_out=True
        too_large=stdout.tell()>32_000_000
        stdout.seek(0)
        raw=stdout.read(32_000_000)
        if proc.returncode or timed_out or too_large:
            stderr.seek(0)
            error=(raw+b'\n'+stderr.read(120000)).decode('utf8',errors='replace')
            check_failure(error,failed=True)
            if timed_out:
                raise ReviewError('40분 시간 한도')
            if too_large:
                raise ReviewError('출력 크기 한도 초과')
            raise ReviewError(f'{MODELS[name][0]} 실행 오류 ({proc.returncode})')
        try:
            return parse(name,raw)
        except ReviewRefusal:
            raise
        except ReviewError:
            stderr.seek(0)
            check_failure(stderr.read(120000).decode('utf8',errors='replace'),failed=True)
            raise
