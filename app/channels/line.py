import base64,hashlib,hmac
import requests
from app.config import settings

def verify(body,signature):
    expected=base64.b64encode(hmac.new(settings.line_secret.encode(),body,hashlib.sha256).digest()).decode()
    return bool(settings.line_secret) and hmac.compare_digest(expected,signature)

def send(endpoint,payload,retry_key=None):
    if not settings.line_token: raise RuntimeError('LINE token 未設定')
    headers={'Authorization':'Bearer '+settings.line_token}
    if retry_key: headers['X-Line-Retry-Key']=retry_key
    r=requests.post('https://api.line.me/v2/bot/message/'+endpoint,json=payload,headers=headers,timeout=(2,4))
    accepted_id = r.headers.get('x-line-accepted-request-id')
    if not (retry_key and r.status_code==409 and accepted_id):
        r.raise_for_status()
    if r.status_code not in (200,409):
        raise RuntimeError('Unexpected LINE response status')
    return {'http_status':r.status_code,'request_id':r.headers.get('x-line-request-id'),
            'accepted_request_id':accepted_id,'delivery_status':'api_accepted_only'}

def reply(token,text):
    message={'type':'text','text':text[:4900]} if isinstance(text,str) else text
    send('reply',{'replyToken':token,'messages':[message]})
def _clip(text,limit=4900):
    # LINE counts UTF-16 units; a plain [:n] can exceed the limit with emoji.
    out,used=[],0
    for ch in text:
        used+=2 if ord(ch)>0xFFFF else 1
        if used>limit:break
        out.append(ch)
    return ''.join(out)
def push(user,text,key): return send('push',{'to':user,'messages':[{'type':'text','text':_clip(text)}]},key)
def push_message(user,message,key):
    """Push one immutable LINE message object using the existing retry-key path."""
    if not isinstance(message,dict) or message.get('type') not in ('text','flex'):
        raise ValueError('不支援的 LINE 訊息格式')
    return send('push',{'to':user,'messages':[message]},key)
def push_messages(user,messages,key):
    """Push 1-5 message objects in ONE request: one retry key, billed once per recipient."""
    if (not isinstance(messages,list) or not 1<=len(messages)<=5 or
            any(not isinstance(m,dict) or m.get('type') not in ('text','flex') for m in messages)):
        raise ValueError('不支援的 LINE 訊息格式')
    return send('push',{'to':user,'messages':messages},key)
def push_payload(user,payload,key):
    """Send a stored outbox payload exactly as it was stored: text, one object or a list."""
    if isinstance(payload,str):return push(user,payload,key)
    if isinstance(payload,dict):return push_message(user,payload,key)
    if isinstance(payload,list):return push_messages(user,payload,key)
    raise ValueError('不支援的 LINE 訊息格式')

class LineQuotaError(RuntimeError):
    """A quota decision could not be made safely from the LINE response."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _quota_payload(response):
    response.raise_for_status()
    try:
        if response.status_code != 200:
            raise ValueError("unexpected HTTP status")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("expected object")
        return value
    except ValueError:
        raise LineQuotaError("line_quota_invalid_response", "Invalid LINE quota response") from None


def _quota_count(payload, field):
    number = payload.get(field)
    if type(number) is not int or number < 0:
        raise LineQuotaError("line_quota_invalid_response", "Invalid LINE quota count")
    return number


def quota():
    """Return a verified numeric monthly balance; unknown balances block sends."""
    if not settings.line_token:
        raise LineQuotaError("line_quota_token_missing", "LINE quota token not configured")
    headers = {'Authorization': 'Bearer ' + settings.line_token}
    base = 'https://api.line.me/v2/bot/message/'
    target = _quota_payload(requests.get(base + 'quota', headers=headers, timeout=(2, 4)))
    kind = target.get('type')
    if kind == 'none':
        # No monthly target limit is not a numeric balance, a free allowance,
        # or permission to relax the automated worker's spending guard.
        raise LineQuotaError("line_quota_no_target_limit", "LINE did not specify a monthly target limit")
    if kind != 'limited':
        raise LineQuotaError("line_quota_invalid_response", "Unrecognized LINE quota type")
    limit = _quota_count(target, 'value')
    used = _quota_payload(requests.get(base + 'quota/consumption', headers=headers, timeout=(2, 4)))
    return max(0, limit - _quota_count(used, 'totalUsage'))
