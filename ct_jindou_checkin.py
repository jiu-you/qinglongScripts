#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# cron: 5 8,12,20 * * *
# new Env('中国电信金豆签到')
"""中国电信 App 签到任务（青龙面板 / 单文件）

功能：每日签到 → 赚金豆任务 → 三个金豆转盘（日常/签到/福利）→ 云宝喂养 / 等级金豆

环境变量
--------
CT_PHONE      手机号（必填）
CT_PASSWORD   服务密码（必填）
CT_TASKS      任务，逗号分隔，默认 sign,warm_welfare,earn,wheel,yunbao
CT_WHEEL_TIMES     转盘最多抽几次，默认 3
CT_WHEEL_REQUIRE_PHONE  抽奖门槛：true=有话费或金豆中奖率高才抽，false=一律抽，默认 true
CT_WHEEL_MIN_BEAN_RATE  无话费时，金豆中奖率达到多少才抽，默认 0.4（40%）
CT_YUNBAO_FEED     喂养次数：-1 喂到上限（默认），0 不喂，正数限制次数
CT_PROXY      代理，如 http://127.0.0.1:7890

首次使用
--------
设备需要先做一次短信授权（只需一次，长期有效），否则密码登录返回 3006。
先运行 tools/ct-jindou-sign/get_deviceid.py 完成授权，然后运行本脚本。

依赖：pip install requests
      （pycryptodome 可选，装不上会自动用同目录的 purecrypto.py）
"""
import base64
import hashlib
import json
import os
import random
import re
import sys
import time
import traceback
from datetime import datetime

import requests

try:
    from notify import send as ql_send
except Exception:
    ql_send = None

try:
    from Crypto.Cipher import AES, DES3, PKCS1_v1_5
    from Crypto.PublicKey import RSA
    from Crypto.Util.Padding import pad, unpad
except (ImportError, OSError):  # 不可用时使用 tools 中的纯 Python 实现
    import os as _os
    import sys as _sys
    _fallback_dir = _os.path.join(
        _os.path.dirname(_os.path.abspath(__file__)), 'tools', 'ct-jindou-sign'
    )
    _sys.path.insert(0, _fallback_dir)
    from purecrypto import AES, DES3, PKCS1_v1_5, RSA, pad, unpad

# ============================================================
# 常量（公开协议常量，不含任何账号信息）
# ============================================================
LOGIN_HOST = 'https://appgologin.189.cn:9031'
SIGN_HOST = 'https://wappark.189.cn'
MALL_HOST = 'https://waphub.189.cn'
SIGN_PAGE = '/resources/dist/signNew.html'
WARM_WELFARE_PAGE = '/resources/shortMessage/rearendMoneyWap.html?cmpid=dianxin_d223'
MALL_PAGE = '/JinDouMall/JinDouMall_luckDraw.html'

# 登录密码加密公钥（1024 位）
LOGIN_RSA_B64 = (
    'MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDBkLT15ThVgz6/NOl6s8GNPofd'
    'WzWbCkWnkaAm7O2LjkM1H7dMvzkiqdxU02jamGRHLX/ZNMCXHnPcW/sDhiFCBN18'
    'qFvy8g6VYb9QtroI09e176s+ZCtiv7hbin2cCTj99iUpnEloZm19lwHyo69u5UMi'
    'PMpq0/XKBO8lYhN/gwIDAQAB'
)
# 业务数据 para 加密公钥（1024 位）
DATA_RSA_PEM = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC+ugG5A8cZ3FqUKDwM57GM4io6
JGcStivT8UdGt67PEOihLZTw3P7371+N47PrmsCpnTRzbTgcupKtUv8ImZalYk65
dU8rjC/ridwhw9ffW2LBwvkEnDkkKKRi2liWIItDftJVBiWOh17o6gfbPoNrWORc
Adcbpk2L+udld5kZNwIDAQAB
-----END PUBLIC KEY-----"""
DES3_KEY = b'1234567`90koiuyhgtfrdews'
SIGN_AES_KEY = b'34d7cb0bcdf07523'
MALL_AES_KEY = b'telecom_wap_2018'
# 原生登录域：与 clientType 声明一致的 iOS UA
UA_NATIVE = 'P216010901'
# H5 业务域：必须用 WebView UA，否则被瑞数拦成 412
UA_H5 = ('Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 '
         '(KHTML, like Gecko) Version/4.0 Chrome/120.0.0.0 Mobile Safari/537.36')
NATIVE_HOSTS = ('appgologin.189.cn', 'appgo.189.cn', 'appgoad.189.cn',
                'appfuwu.189.cn', 'xbk.189.cn')

def ua_for(url):
    return UA_NATIVE if any(h in url for h in NATIVE_HOSTS) else UA_H5
RSA_CHUNK = 32

CACHE_FILE = os.environ.get('CT_CACHE_FILE') or (
    '/ql/data/config/ct_jindou_cache.json'
    if os.path.isdir('/ql/data/config')
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), '.ct_cache.json')
)

# ============================================================
# 配置
# ============================================================
def _env(k, d=''):
    v = os.environ.get(k)
    return v.strip() if v and v.strip() else d

def _bool(k, d=True):
    v = _env(k, '').lower()
    return d if not v else v in ('1', 'true', 'yes', 'on', 'y')

def _int(k, d=0):
    try:
        return int(_env(k, str(d)))
    except Exception:
        return d

def _float(k, d=0.0):
    try:
        return float(_env(k, str(d)))
    except Exception:
        return d

CFG = {
    # 支持多账号：用 & 分隔，例如 138xxx&139xxx
    'phone': _env('CT_PHONE'),
    'password': _env('CT_PASSWORD'),
    'tasks': [t.strip() for t in _env('CT_TASKS', 'sign,warm_welfare,earn,wheel,yunbao').split(',') if t.strip()],
    'wheel_times': _int('CT_WHEEL_TIMES', 3),
    'wheel_require_phone': _bool('CT_WHEEL_REQUIRE_PHONE', True),
    'wheel_min_bean_rate': _float('CT_WHEEL_MIN_BEAN_RATE', 0.4),
    'yunbao_feed': _int('CT_YUNBAO_FEED', -1),
    'proxy': _env('CT_PROXY', ''),
}

def accounts():
    """解析多账号，支持两种写法：

    1) CT_PHONE=号1&号2&号3   CT_PASSWORD=密码1&密码2&密码3
    2) CT_PHONE=号1#密码1&号2#密码2      （密码写在一起，便于青龙单条配置）
    """
    raw_phone = CFG['phone']
    raw_pwd = CFG['password']

    segs = [x.strip() for x in re.split(r'[&\r\n]+', raw_phone) if x.strip()]

    # 写法 2：号#密码
    if any('#' in s for s in segs):
        out = []
        for seg in segs:
            if '#' in seg:
                p, w = seg.split('#', 1)
                out.append((p.strip(), w.strip()))
            else:
                out.append((seg, ''))
        return [(p, w) for p, w in out if p]

    # 写法 1：两个变量分别用 & 分隔
    pwds = [x.strip() for x in re.split(r'[&\r\n]+', raw_pwd) if x.strip()]
    out = []
    for i, p in enumerate(segs):
        if i < len(pwds):
            w = pwds[i]
        elif len(pwds) == 1:
            w = pwds[0]          # 一个密码配多个号
        else:
            w = ''
        out.append((p, w))
    return out

LOG = []

def log(msg):
    line = '[%s] %s' % (time.strftime('%H:%M:%S'), msg)
    print(line, flush=True)
    LOG.append(line)

def mask(p):
    return p[:3] + '****' + p[-4:] if p and len(p) == 11 else '***'

def notify_summary(title):
    """使用青龙 notify.py 推送脱敏后的执行摘要。"""
    if not ql_send:
        log('未加载青龙通知模块，跳过推送')
        return
    try:
        content = '\n'.join(LOG[-100:])[-10000:]
        ql_send(title, content)
        log('通知推送完成')
    except Exception as e:
        log('通知推送失败: %s' % str(e)[:120])

class RetryError(RuntimeError):
    """网络层连续失败（429/5xx/超时），不能当成 token 失效"""

def _as_int(v, d=0):
    try:
        return int(v)
    except Exception:
        return d

# ============================================================
# 加密
# ============================================================
# xbk 直播平台用的第三个公钥（1024 位）
XBK_RSA_PEM = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDIPOHtjs6p4sTlpFvrx+ESsYkEvyT4JB/dcEbU6C8+yclpcmWEvwZFymqlKQq89laSH4IxUsPJHKIOiYAMzNibhED1swzecH5XLKEAJclopJqoO95o8W63Euq6K+AKMzyZt1SEqtZ0mXsN8UPnuN/5aoB3kbPLYpfEwBbhto6yrwIDAQAB
-----END PUBLIC KEY-----"""

def rsa_b64_xbk(text):
    key = RSA.import_key(XBK_RSA_PEM)
    return base64.b64encode(PKCS1_v1_5.new(key).encrypt(text.encode())).decode()

def shift(s):
    """电信移位编码：每个字符 ord+2"""
    return ''.join(chr((ord(c) + 2) & 0xFFFF) for c in s)

def device_id(phone):
    return hashlib.md5(('CT_IOS_11_%s' % phone).encode()).hexdigest()

def rsa_b64(text, b64key=LOGIN_RSA_B64):
    key = RSA.import_key(base64.b64decode(b64key))
    return base64.b64encode(PKCS1_v1_5.new(key).encrypt(text.encode())).decode()

def aes_hex(text, key=SIGN_AES_KEY):
    c = AES.new(key, AES.MODE_ECB)
    return c.encrypt(pad(text.encode(), 16)).hex()

def aes_dec_hex(hexstr, key=SIGN_AES_KEY):
    c = AES.new(key, AES.MODE_ECB)
    return unpad(c.decrypt(bytes.fromhex(hexstr)), 16).decode()

def aes_b64(obj, key=MALL_AES_KEY):
    t = obj if isinstance(obj, str) else json.dumps(obj, separators=(',', ':'))
    c = AES.new(key, AES.MODE_ECB)
    return base64.b64encode(c.encrypt(pad(t.encode(), 16))).decode()

def des3_enc(text):
    c = DES3.new(DES3_KEY, DES3.MODE_CBC, 8 * b'\0')
    return c.encrypt(pad(text.encode(), 8)).hex()

def des3_dec(hexstr):
    c = DES3.new(DES3_KEY, DES3.MODE_CBC, 8 * b'\0')
    return unpad(c.decrypt(bytes.fromhex(hexstr)), 8).decode()

class Rsa:
    """para 加密：每 32 字节一块，RSA-1024/PKCS1"""
    def __init__(self):
        self.key = RSA.import_key(DATA_RSA_PEM)
        self.c = PKCS1_v1_5.new(self.key)

    def encode(self, obj):
        t = obj if isinstance(obj, str) else json.dumps(obj, separators=(',', ':'), ensure_ascii=False)
        raw = t.encode()
        return b''.join(self.c.encrypt(raw[i:i + RSA_CHUNK])
                        for i in range(0, len(raw), RSA_CHUNK)).hex()

# ============================================================
# HTTP 会话
# ============================================================
class Session:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({'Accept': 'application/json, text/plain, */*',
                               'Accept-Language': 'zh-CN,zh;q=0.9'})
        if CFG['proxy']:
            self.s.proxies = {'http': CFG['proxy'], 'https': CFG['proxy']}
        self._last = 0

    def _wait(self):
        gap = 1.5 - (time.time() - self._last)
        if gap > 0:
            time.sleep(gap)
        self._last = time.time()

    def req(self, method, url, **kw):
        self._wait()
        kw.setdefault('timeout', 30)
        # requests 对 str 类型的 body 按 latin-1 编码，遇到「广西」这类中文直接报错
        if isinstance(kw.get('data'), str):
            kw['data'] = kw['data'].encode('utf-8')
        h = dict(kw.get('headers') or {})
        h.setdefault('User-Agent', ua_for(url))
        kw['headers'] = h
        last = None
        for i in range(3):
            try:
                r = self.s.request(method, url, **kw)
                if r.status_code in (429, 500, 502, 503, 504):
                    last = r
                    time.sleep(2 * (i + 1))
                    continue
                return r
            except requests.RequestException as e:
                last = e
                if i == 2:
                    raise RetryError('网络请求失败: %s' % e) from e
                time.sleep(2 * (i + 1))
        if isinstance(last, requests.Response):
            raise RetryError('HTTP %s 连续重试失败: %s' % (last.status_code, url))
        raise RetryError('连续重试失败: %s' % url)

    def get(self, url, **kw):
        return self.req('GET', url, **kw)

    def post(self, url, **kw):
        return self.req('POST', url, **kw)

    @staticmethod
    def js(r):
        try:
            return r.json()
        except Exception:
            return None

# ============================================================
# 登录
# ============================================================
def load_cache():
    try:
        with open(CACHE_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}

def save_cache(c):
    """原子写入登录缓存，并限制为仅当前用户可读写。"""
    tmp = '%s.tmp.%s' % (CACHE_FILE, os.getpid())
    try:
        parent = os.path.dirname(CACHE_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(c, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CACHE_FILE)
        os.chmod(CACHE_FILE, 0o600)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass

def get_ticket_by_token(token, user_id, phone, s):
    xml = ('<Request><HeaderInfos><Code>getSingle</Code><Timestamp>%s</Timestamp>'
           '<BroadAccount></BroadAccount><BroadToken></BroadToken>'
           '<ClientType>#9.6.1#channel50#iPhone 14 Pro Max#</ClientType>'
           '<ShopId>20002</ShopId><Source>110003</Source><SourcePassword>Sid98s</SourcePassword>'
           '<Token>%s</Token><UserLoginName>%s</UserLoginName></HeaderInfos>'
           '<Content><Attach>test</Attach><FieldData><TargetId>%s</TargetId>'
           '<Url>4a6862274835b451</Url></FieldData></Content></Request>'
           ) % (datetime.now().strftime('%Y%m%d%H%M%S'), token, phone, des3_enc(user_id))
    r = s.post(LOGIN_HOST + '/map/clientXML', data=xml.encode(),
               headers={'Content-Type': 'application/xml; charset=UTF-8', 'user-agent': UA_NATIVE})
    if r is None:
        raise RetryError('换票失败：网络无响应')
    t = r.text or ''
    if '<Ticket>' not in t:
        raise RuntimeError('换票失败: ' + t[:150])
    return des3_dec(t.split('<Ticket>')[1].split('</Ticket>')[0])

def login(s, phone=None, pwd=None):
    phone = phone or CFG['phone']
    pwd = pwd if pwd is not None else CFG['password']
    cache = load_cache()
    hit = cache.get(phone) or {}

    # 复用缓存 token
    if hit.get('token') and hit.get('userId'):
        try:
            uid = get_ticket_by_token(hit['token'], hit['userId'], phone, s)
            return {'token': hit['token'], 'userId': hit['userId'], 'uid': uid, 'cached': True}
        except RetryError:
            raise
        except Exception:
            pass

    dev = device_id(phone)
    ts = datetime.now().strftime('%Y%m%d%H%M%S')
    plain = 'iPhone 14 15.4.0%s%s%s%s0$$$0.' % (dev[:12], phone, ts, pwd)
    body = {
        'content': {'fieldData': {
            'accountType': '', 'authentication': shift(pwd),
            'deviceUid': '3' + phone, 'isChinatelecom': '0',
            'loginAuthCipherAsymmertric': rsa_b64(plain),
            'loginType': '4', 'phoneNum': shift(phone),
            'systemVersion': '15.4.0', 'androidId': shift(dev),
        }, 'attach': 'iPhone'},
        'headerInfos': {
            'code': 'userLoginNormal', 'clientType': '#12.2.0#channel50#iPhone 14 Pro#',
            'timestamp': ts, 'shopId': '20002', 'source': '110003',
            'sourcePassword': 'Sid98s', 'userLoginName': shift(phone),
        },
    }
    r = s.post(LOGIN_HOST + '/login/client/userLoginNormal', json=body,
               headers={'Content-Type': 'application/json; charset=UTF-8',
                        'Accept': 'application/json', 'user-agent': UA_NATIVE})
    j = Session.js(r) or {}
    resp = j.get('responseData') or {}
    code = str(resp.get('resultCode') or '')
    data = ((resp.get('data') or {}).get('loginSuccessResult')) or {}
    if code != '0000' or not data.get('token'):
        if code == '3006':
            raise RuntimeError('登录失败[3006] 设备未信任：请先运行 get_deviceid.py 完成一次性授权')
        raise RuntimeError('登录失败[%s]: %s' % (code, resp.get('resultDesc') or '无描述'))

    out = {'token': data['token'], 'userId': data.get('userId')}
    out['uid'] = get_ticket_by_token(out['token'], out['userId'], phone, s)
    cache[phone] = {'token': out['token'], 'userId': out['userId'], 'deviceId': dev,
                    't': int(time.time())}
    save_cache(cache)
    return out

# ============================================================
# 签到域
# ============================================================
class Sign:
    def __init__(self, s, ticket):
        self.s = s
        self.ticket = ticket
        self.rsa = Rsa()
        self.sign = None
        self.acc_id = None
        self.phone = None
        self.token = ''
        self.user_id = ''

    def open(self):
        self.s.get(SIGN_HOST + SIGN_PAGE, params={
            'ticket': self.ticket, 'version': '13.5.0', 'cmpid': 'signin-khd-myjh-jt'},
            headers={'Referer': SIGN_HOST + '/'})
        r = self.s.get(SIGN_HOST + '/jt-sign/ssoHomLogin', params={'ticket': self.ticket})
        j = Session.js(r) or {}
        if str(j.get('resoultCode')) != '0':
            r = self.s.get(SIGN_HOST + '/jt-sign/ssoHomLogin')
            j = Session.js(r) or {}
        if str(j.get('resoultCode')) != '0':
            raise RuntimeError('取 sign 失败: %s' % str(j)[:150])
        self.sign = j.get('sign')
        self.acc_id = j.get('accId')
        if j.get('userNum'):
            try:
                self.phone = aes_dec_hex(j['userNum'])
            except Exception:
                pass
        return j

    def _h(self, path):
        h = {'Content-Type': 'application/json;charset=utf-8',
             'Referer': SIGN_HOST + SIGN_PAGE}
        if self.sign:
            h['sign'] = self.sign
        return h

    def api(self, path, body=None):
        url = SIGN_HOST + path
        if body is None:
            return Session.js(self.s.get(url, headers=self._h(path)))
        return Session.js(self.s.post(url, data=json.dumps(body, separators=(',', ':'), ensure_ascii=False),
                                     headers=self._h(path)))

    def para(self, path, obj):
        return self.api(path, {'para': self.rsa.encode(obj)})

    def _p(self):
        return self.phone or self.acc_id

    # ---- 业务 ----
    def status(self):
        return self.para('/jt-sign/api/home/userStatusInfo', {'phone': self._p()})

    def coin(self):
        j = self.para('/jt-sign/api/home/userCoinInfo', {'phone': self._p()}) or {}
        if j.get('totalCoin') is None:
            return None
        try:
            return int(j['totalCoin'])
        except Exception:
            return None

    def do_sign(self):
        return self.api('/jt-sign/webSign/sign', {'encode': aes_hex(json.dumps(
            {'phone': self._p(), 'sysType': '20002', 'date': int(time.time() * 1000)},
            separators=(',', ':')))})

    def continue_days(self):
        return self.para('/jt-sign/webSign/continueSignDays', {'phone': self._p()})

    def exchange_prize(self, t='7'):
        return self.para('/jt-sign/webSign/exchangePrize', {'phone': self._p(), 'type': str(t)})

    # ---- 赚金豆 ----
    def tasks(self):
        j = self.para('/jt-sign/webSign/homepage',
                      {'phone': self._p(), 'shopId': '20001', 'type': 'hg_qd_zrwzjd'}) or {}
        items = (((j.get('data') or {}).get('biz') or {}).get('adItems') or [])
        out = []
        for it in items:
            if not it.get('taskId'):
                continue
            out.append({'title': it.get('title') or '', 'taskId': it['taskId'],
                        'rewardId': it.get('rewardId') or '',
                        'state': str(it.get('taskState')),
                        'kind': str(it.get('contentOne'))})
        return out

    def complete(self, task_id):
        return self.para('/jt-sign/webSign/polymerize', {'phone': self._p(), 'jobId': task_id})

    def receive(self, reward_id):
        return self.para('/jt-sign/paradise/receiveReward',
                         {'phone': self._p(), 'rewardId': reward_id or ''})

    def open_msg(self):
        return self.para('/jt-sign/paradise/openMsg', {'phone': self._p()})

    def share(self):
        body = {'headerInfos': {
            'code': 'sharingGetGold', 'timestamp': datetime.now().strftime('%Y%m%d%H%M%S'),
            'broadAccount': '', 'broadToken': '',
            'clientType': '#9.6.1#channel50#iPhone 14 Pro Max#', 'shopId': '20002',
            'source': '110003', 'sourcePassword': 'Sid98s',
            'token': self.token, 'userLoginName': self._p()},
            'content': {'attach': 'test', 'fieldData': {
                'shareSource': '3', 'userId': self.user_id, 'account': shift(self._p())}}}
        r = self.s.post('https://appfuwu.189.cn:9021/query/sharingGetGold', json=body,
                        headers={'Content-Type': 'application/json; charset=UTF-8',
                                 'user-agent': UA_NATIVE})
        return Session.js(r)

    # ---- 直播平台（xbk）----
    def xbk_usercode(self):
        """第一步：从 jump 的 Location 里取 usercode（必须不跟随重定向）"""
        r = self.s.s.get('https://xbk.189.cn/xbkapi/api/auth/jump',
                         params={'userID': self.ticket, 'version': '9.3.3',
                                 'type': 'room', 'l': 'renwu'},
                         headers={'User-Agent': UA_NATIVE},
                         allow_redirects=False, timeout=20)
        loc = r.headers.get('Location') or r.headers.get('location') or ''
        m = re.search(r'usercode=(\w+)', loc)
        if not m:
            # 有些情况下 usercode 直接出现在 body
            m = re.search(r'usercode=(\w+)', r.text or '')
        return m.group(1) if m else None

    def xbk_token(self, usercode):
        """第二步：usercode 换 xtoken"""
        r = self.s.s.post('https://xbk.189.cn/xbkapi/api/auth/userinfo/codeToken',
                          json={'usercode': usercode},
                          headers={'Content-Type': 'application/json; charset=UTF-8',
                                   'User-Agent': UA_NATIVE}, timeout=20)
        j = Session.js(r) or {}
        if j.get('code') != 0:
            raise RuntimeError('xbk 换 token 失败: %s' % str(j)[:120])
        return ((j.get('data') or {}).get('token')) or ''

    def xbk_auth(self):
        """完整鉴权：usercode -> xtoken -> Authorization"""
        code = self.xbk_usercode()
        if not code:
            raise RuntimeError('未取到 usercode')
        tok = self.xbk_token(code)
        if not tok:
            raise RuntimeError('未取到 xtoken')
        # xbk 要求 Authorization: Bearer <RSA_3(base64(xtoken))>
        self._xbk_auth = 'Bearer ' + rsa_b64_xbk(tok)
        return self._xbk_auth

    def _xbk_headers(self):
        h = {'Content-Type': 'application/json; charset=UTF-8', 'User-Agent': UA_NATIVE}
        if getattr(self, '_xbk_auth', None):
            h['Authorization'] = self._xbk_auth
        return h

    def live_watch(self, lid=None):
        lid = lid or random.randint(1000, 1999)
        r = self.s.s.post('https://xbk.189.cn/xbkapi/lteration/liveTask/index/watchLiveInit',
                          json={'period': 1, 'liveId': lid},
                          headers=self._xbk_headers(), timeout=20)
        return Session.js(r)

    def live_like(self, lid=None):
        lid = lid or random.randint(1000, 1999)
        r = self.s.s.post('https://xbk.189.cn/xbkapi/lteration/room/like',
                          json={'account': self._p(), 'liveId': lid},
                          headers=self._xbk_headers(), timeout=20)
        return Session.js(r)

    # ---- 云宝 ----
    def yb_info(self):
        return self.para('/jt-sign/paradise/getParadiseInfo', {'phone': self._p()})

    def yb_food(self):
        return self.para('/jt-sign/paradise/food', {'phone': self._p()})

    def yb_rights(self):
        return self.para('/jt-sign/paradise/queryLevelRightInfo',
                         {'type': 'hg_qd_djqydh', 'accId': self.acc_id, 'shopId': '20001'})

    def yb_claim_level(self):
        """领取云宝当前等级的金豆权益（showType 9002）

        返回 (成功, 已领, 失败, 过级未领)

        官方 H5 只展示当前等级：quanyiList = resp["V" + currentLevel]。
        低等级档位对高等级账号会返回「你还未达到该等级」，不再发起请求。
        """
        info = self.yb_info() or {}
        lm = (info.get('userInfo') or {}).get('levelInfoMap') or {}
        try:
            level = int(lm.get('level') or 1)
        except Exception:
            level = 1
        rights = self.yb_rights() or {}
        try:
            cur = int(rights.get('currentLevel') or level)
        except Exception:
            cur = level
        ok, skip, bad, past = [], [], [], []

        for lv in range(1, cur):
            for it in (rights.get('V%d' % lv) or []):
                if str(it.get('showType')) != '9002':
                    continue
                if str(it.get('isReceive')).lower() not in ('true', '1'):
                    past.append('V%d %s' % (lv, it.get('title') or ''))

        for it in (rights.get('V%d' % cur) or []):
            # showType 9002 = 金豆权益，其它类型不动
            if str(it.get('showType')) != '9002':
                continue
            title = str(it.get('title') or '')
            if str(it.get('isReceive')).lower() in ('true', '1'):
                skip.append('V%d %s' % (cur, title))
                continue
            body = {'id': it.get('activityId'), 'accId': self.acc_id,
                    'showType': it.get('showType'), 'showEffect': it.get('showEffect'),
                    'czValue': '0'}
            try:
                r = self.para('/jt-sign/paradise/receiverRights', body) or {}
            except Exception as e:
                bad.append('V%d %s（%s）' % (cur, title, str(e)[:40]))
                continue
            if str(r.get('resoultCode')) == '0':
                ok.append('V%d %s' % (cur, title))
            else:
                msg = str(r.get('resoultMsg') or r.get('resoultCode') or '')
                if '未达到' in msg or '已领取' in msg or '已兑换' in msg:
                    skip.append('V%d %s（%s）' % (cur, title, msg))
                else:
                    bad.append('V%d %s（%s）' % (cur, title, msg))
            time.sleep(1)
        return ok, skip, bad, past

    # ---- 签到大转盘（金豆奖品）----
    def wheel_attribution(self):
        if not getattr(self, '_att', None):
            r = self.para('/jt-sign/getAttribution', {'phone': self.acc_id}) or {}
            d = r.get('data') or {}
            self._att = {'provinceCode': str(d.get('provinceCode') or ''),
                         'province': str(d.get('province') or ''),
                         'cityCode': str(d.get('cityCode') or ''),
                         'city': str(d.get('city') or '')}
        return self._att

    def sign_wheel_info(self):
        """签到大转盘状态：剩余次数、单次消耗、当前金豆、奖品池"""
        a = self.wheel_attribution()
        r = self.para('/jt-sign/activity/getWheelStatusAndInfo',
                      {'phone': self.acc_id, 'provinceCode': a['provinceCode']}) or {}
        if str(r.get('resoultCode')) != '0':
            return {'ok': False, 'msg': str(r.get('resoultMsg') or r.get('resoultCode') or '未知')}
        d = r.get('data') or {}
        return {'ok': True,
                'left': _as_int(d.get('remainCount')),
                'cost': _as_int(d.get('amount'), 20),
                'beans': _as_int(d.get('beanAmount')),
                'prizes': d.get('prizeList') or [],
                'instructions': str(d.get('instructions') or '')}

    def sign_wheel_spin(self):
        """抽一次签到大转盘，返回 {'ok':bool,'prize':str,'type':str,'msg':str}"""
        a = self.wheel_attribution()
        body = {'phone': self.acc_id,
                'provinceCode': a['provinceCode'], 'province': a['province'],
                'cityCode': a['cityCode'], 'city': a['city']}
        r = self.para('/jt-sign/activity/wheelRewardSubmit', body) or {}
        d = r.get('data') or {}
        code = r.get('code') if r.get('code') is not None else r.get('resoultCode')
        ok = str(code) == '0'
        return {'ok': ok,
                'prize': str(d.get('prizeName') or d.get('title') or ''),
                'type': str(d.get('prizeType') or ''),
                'msg': '' if ok else str(r.get('resoultMsg') or r.get('desc') or r)[:80]}

# ============================================================
# 商城 / 话费转盘
# ============================================================
METHOD_CODE = {
    '/gateway/golden/api/queryInfo': 'I00004',
    '/gateway/golden/api/queryTurnTable': 'I00006',
    '/gateway/golden/api/queryMonthTurnTable': 'I00015',
    '/gateway/golden/api/lottery': 'I00012',
    '/gateway/standQuery/detail/check': 'I01002',
}
NEED_USERTYPE = {'/gateway/golden/api/queryTurnTable',
                 '/gateway/golden/api/queryMonthTurnTable',
                 '/gateway/golden/api/lottery'}

class Mall:
    def __init__(self, s, uid):
        self.s = s
        self.uid = uid
        self.token = None
        self.user_type = '1'
        self.activity_id = None
        self.cost = 20
        self.month_cost = 20

    def login(self):
        self.s.get(MALL_HOST + MALL_PAGE, params={'ticket': self.uid},
                   headers={'Referer': MALL_HOST + '/'})
        body = aes_b64({'ticket': self.uid,
                        'backUrl': 'https%3A%2F%2Fwapact.189.cn%3A9001',
                        'platformCode': 'P201010301', 'loginType': 2})
        r = self.s.post(MALL_HOST + '/unified/user/login', data=body,
                        headers={'Content-Type': 'application/json;charset=utf-8'})
        j = Session.js(r) or {}
        if j.get('code') != 0:
            raise RuntimeError('商城登录失败: %s' % str(j)[:150])
        self.token = (j.get('biz') or {}).get('token')
        return j

    def api(self, path, method='GET', body=None):
        p = path.split('?')[0]
        h = {'Authorization': 'Bearer ' + (self.token or ''),
             'Accept': 'application/json, text/javascript, */*; q=0.01',
             'X-Requested-With': 'XMLHttpRequest', 'fcode': 'p201041201',
             'Referer': MALL_HOST + MALL_PAGE}
        if p in METHOD_CODE:
            h['methodCode'] = METHOD_CODE[p]
        if body is not None:
            h['Content-Type'] = 'application/json;charset=utf-8'
        q = {'_': str(int(time.time() * 1000))}
        if p in NEED_USERTYPE:
            q['userType'] = self.user_type
        if p.startswith('/gateway/standQuery/detail/') and self.activity_id:
            q['activityId'] = self.activity_id
        kw = {'headers': h, 'params': q}
        if body is not None:
            kw['data'] = json.dumps(body, separators=(',', ':'), ensure_ascii=False)
        return Session.js(self.s.req(method, MALL_HOST + path, **kw))

    def beans(self):
        j = self.api('/gateway/golden/api/queryInfo') or {}
        biz = j.get('biz') or {}
        if biz.get('userType'):
            self.user_type = str(biz['userType'])
        v = biz.get('amountTotal')
        if v is None:
            return None
        try:
            return int(v)
        except Exception:
            return None

    def check(self):
        j = self.api('/gateway/standQuery/detail/check') or {}
        ri = (j.get('biz') or {}).get('resultInfo') or {}
        if ri.get('activitieId'):
            self.activity_id = ri['activitieId']
        return ri

    def wheel(self):
        j = self.api('/gateway/golden/api/queryTurnTable') or {}
        if j.get('code') != 0:
            return None
        biz = j.get('biz') or {}
        # 大转盘活动 ID 与单次消耗金豆，都挂在 queryTurnTable 的 biz 里
        wt = biz.get('wzTurntable') or {}
        if wt.get('code'):
            self.activity_id = str(wt['code'])
        try:
            self.cost = int(biz.get('xiaoHaoCount') or 20)
        except Exception:
            self.cost = 20
        return biz.get('turntableList') or []

    def lottery(self):
        if not self.activity_id:
            self.check()
        j = self.api('/gateway/golden/api/lottery', 'POST', {'activityId': self.activity_id}) or {}
        biz = j.get('biz') or {}
        ri = biz.get('resultInfo') or {}
        return {'code': str(j.get('code') if j.get('code') is not None else ''),
                'result': str(biz.get('resultCode') if biz.get('resultCode') is not None else ''),
                'prize': ri.get('title'), 'type': ri.get('type'),
                'is_phone': str(ri.get('type')) == '1' or '话费' in (str(ri.get('winPromotion') or '') + str(ri.get('title') or '')),
                'beans_after': biz.get('amountTotal'),
                'msg': str(j.get('msg') or biz.get('resultMsg') or '')}

    # ---- 月度大转盘（奖品全是话费）----
    def month_wheel(self):
        j = self.api('/gateway/golden/api/queryMonthTurnTable') or {}
        if j.get('code') != 0:
            return None
        biz = j.get('biz') or {}
        try:
            self.month_cost = int(biz.get('xiaoHaoCount') or self.cost)
        except Exception:
            self.month_cost = self.cost
        return biz.get('turntableList') or []

    def month_lottery(self):
        j = self.api('/gateway/golden/api/lottery', 'POST', {'type': '1', 'activityId': ''}) or {}
        biz = j.get('biz') or {}
        ri = biz.get('resultInfo') or {}
        return {'code': str(j.get('code') if j.get('code') is not None else ''),
                'result': str(biz.get('resultCode') if biz.get('resultCode') is not None else ''),
                'prize': ri.get('title'),
                'is_phone': str(ri.get('type')) == '1'
                            or '话费' in (str(ri.get('winPromotion') or '') + str(ri.get('title') or '')),
                'beans_after': biz.get('amountTotal'),
                'msg': str(j.get('msg') or biz.get('resultMsg') or '')}

# ============================================================
# 天天有礼大转盘（翼支付福利域）
# ============================================================
class Welfare:
    """翼支付福利域 /yzf1/welfare/：奖品是 66/166/266 金豆 + 10 元券

    登录用 App 的 ticket 换 userId/sessionKey，同时下发加密后的
    phone(productNo) 和 authorId，后续请求原样回传即可。
    """

    def __init__(self, s, uid):
        self.s = s
        self.uid = uid
        self.user_id = ''
        self.session_key = ''
        self.phone = ''
        self.author_id = ''
        self.province = ''
        self.city = ''
        self.city_code = ''
        self.province_code = ''
        self.cost = 20

    def _h(self, auth=True):
        h = {'apptype': '02',
             'Accept': 'application/json, text/plain, */*',
             'Content-Type': 'application/json;charset=UTF-8',
             'Origin': MALL_HOST,
             'Referer': MALL_HOST + '/flcj1/'}
        if auth:
            h['userid'] = self.user_id
            h['sessionkey'] = self.session_key
        return h

    def _post(self, path, body):
        r = self.s.post(MALL_HOST + path,
                        data=json.dumps(body, separators=(',', ':'), ensure_ascii=False),
                        headers=self._h())
        return Session.js(r) or {}

    def login(self):
        r = self.s.post(MALL_HOST + '/yzf1/dispatch/login',
                        data=json.dumps({'appType': '02', 'authCode': self.uid, 'loginType': '1'},
                                        separators=(',', ':')),
                        headers=self._h(False))
        j = Session.js(r) or {}
        res = j.get('result') or {}
        if not j.get('success') or not res.get('userId'):
            raise RuntimeError('福利域登录失败: %s' % str(j)[:120])
        self.user_id = res.get('userId') or ''
        self.session_key = res.get('sessionKey') or ''
        self.phone = res.get('productNo') or ''
        self.author_id = res.get('authorId') or ''
        self.province = res.get('province') or ''
        self.city = res.get('city') or ''
        self.city_code = res.get('cityCode') or ''
        self.province_code = res.get('provinceCode') or ''
        return res

    def _base(self):
        return {'phone': self.phone, 'provinceCode': self.province_code,
                'authorId': self.author_id}

    def status(self):
        j = self._post('/yzf1/welfare/getWheelStatusAndInfo', self._base())
        if not j.get('success'):
            return {}
        r = j.get('result') or {}
        try:
            left = int(r.get('remainCount') or 0)
        except Exception:
            left = 0
        try:
            cost = int(r.get('amount') or 20)
        except Exception:
            cost = 20
        try:
            beans = int(r.get('beanAmount') or 0)
        except Exception:
            beans = 0
        return {'name': r.get('name') or '天天有礼大转盘',
                'left': left, 'cost': cost, 'beans': beans,
                'prizes': r.get('prizeList') or [],
                'instructions': str(r.get('instructions') or '')}

    def submit(self):
        body = self._base()
        body.update({'province': self.province, 'cityCode': self.city_code,
                     'city': self.city})
        j = self._post('/yzf1/welfare/wheelRewardSubmit', body)
        r = j.get('result') or {}
        return {'ok': bool(j.get('success')) and bool(r.get('prizeName')),
                'prize': r.get('prizeName'),
                'type': str(r.get('prizeType') or ''),
                'msg': str(j.get('errorMsg') or j.get('errorCode') or '')}

# ============================================================
# 任务
# ============================================================
def task_sign(sc):
    st = sc.status() or {}
    d = st.get('data') or {}
    if str(st.get('resoultCode')) != '0':
        log('[签到] 状态查询失败: %s' % str(st.get('resoultMsg') or st)[:100])
        return
    if _as_int(d.get('isSign')) == 1:
        log('[签到] 今日已签到（连续 %s 天）' % d.get('signDay'))
    else:
        r = sc.do_sign() or {}
        rd = r.get('data') or {}
        if str(r.get('resoultCode')) == '0' and _as_int(rd.get('code')) == 1:
            log('[签到] 成功 +%s 金豆，累计 %s 天' % (rd.get('coin'), rd.get('totalDay')))
        else:
            log('[签到] 失败: %s' % str(r.get('resoultMsg') or r)[:100])
    # 连签抽奖：28 天同时能被 7 整除，取命中的最大档，避免重复抽
    try:
        c = sc.continue_days() or {}
        days = _as_int(c.get('continueSignDays'))
        hit = [t for t in (7, 15, 28) if days and days % t == 0]
        if hit:
            t = max(hit)
            r = sc.exchange_prize(t) or {}
            if str(r.get('resoultCode')) == '0':
                biz = ((r.get('prizeDetail') or {}).get('biz') or {})
                log('[连签抽奖] %d 天档 → %s' % (t, biz.get('winTitle') or '已抽'))
            else:
                log('[连签抽奖] %d 天档未成功：%s'
                    % (t, str(r.get('resoultMsg') or r)[:100]))
    except Exception as e:
        log('[连签抽奖] 异常：%s' % str(e)[:120])

def task_warm_welfare(s, ticket):
    """按暖心福利包 H5 的资格查询结果领取本月福利。"""
    tag = '[暖心福利包] '
    page = SIGN_HOST + WARM_WELFARE_PAGE
    try:
        auth = Session.js(s.get(SIGN_HOST + '/jt-sign/ssoHomLoginCommon',
                                params={'ticket': ticket}, headers={'Referer': page},
                                allow_redirects=False))
        if not isinstance(auth, dict) or str(auth.get('resoultCode')) != '0' or not auth.get('accId'):
            log(tag + '活动登录未成功，跳过')
            return

        rsa = Rsa()
        headers = {'Referer': page, 'User-Agent': UA_H5}

        def request(action, payload):
            url = SIGN_HOST + '/jt-sign/welfare/' + action
            body = {'para': rsa.encode(payload)}
            if action == 'receive':
                # 领取响应丢失时，不自动重发；下次签到先重新查资格。
                s._wait()
                response = s.s.post(url, json=body, headers=headers, timeout=30,
                                    allow_redirects=False)
            else:
                response = s.post(url, json=body, headers=headers, allow_redirects=False)
            result = Session.js(response)
            return result if isinstance(result, dict) else {}

        info = request('getInfo', {'configCode': 'nxflb'})
        if str(info.get('resoultCode')) != '0' or not isinstance(info.get('data'), list):
            log(tag + '活动状态查询失败，跳过')
            return
        if not info['data']:
            log(tag + '活动未开放，跳过')
            return

        # H5 的 phone 字段传活动 SSO 返回的 accId，不传明文手机号。
        account = {'phone': auth['accId']}
        code = str(request('check', account).get('resoultCode'))
        if code == '1':
            previous = request('receiveInfo', account)
            if str(previous.get('resoultCode')) == '0' and previous.get('data'):
                log(tag + '已有领取记录，可在中国电信 App 的「我的福利包」查看')
            else:
                log(tag + '当前无需重复领取，未查到福利明细')
            return
        if code != '0':
            log(tag + '资格未确认，跳过领取')
            return

        result = request('receive', account)
        detail = result.get('data')
        if (str(result.get('resoultCode')) == '0' and isinstance(detail, dict)
                and (str(detail.get('resoultCode')) == '0' or str(detail.get('code')) == '0')):
            log(tag + '领取成功，可在中国电信 App 的「我的福利包」查看')
        else:
            log(tag + '领取未获确认，下次先查询资格')
    except Exception as e:
        log(tag + '流程异常（%s）' % type(e).__name__)


EARN_SKIP_TITLE = {
    '观看短视频': '需真实播放，接口不结算',
    'AI数字人': '需真实访问，接口不结算',
    '充话费': '需真实支付，接口不结算',
    '查看我的金豆': '需原生页面浏览，接口不结算',
}

def task_earn(sc):
    log('[赚金豆] 开始处理任务…')
    before = sc.coin()
    last = before
    paid = skipped = failed = done = 0
    seen = set()

    # 任务列表是动态的：领完一个可能解锁新任务，所以跑多轮，直到没有新任务
    for rnd in range(1, 4):
        round_done = 0
        try:
            tasks = sc.tasks()
        except Exception as e:
            log('[赚金豆] 拉取任务失败: %s' % str(e)[:120])
            break

        todo = [t for t in tasks if t['state'] in ('0', '1') and t['taskId'] not in seen]
        if not todo:
            if rnd == 1:
                log('[赚金豆] 没有可做的任务（共 %d 个）' % len(tasks))
            break
        log('[赚金豆] 第 %d 轮：待处理 %d 个（共 %d 个），当前 %s 金豆'
            % (rnd, len(todo), len(tasks), last if last is not None else '?'))

        for i, t in enumerate(todo, 1):
            tag = '%d/%d' % (i, len(todo))
            title = t['title'][:18]
            k = t['kind']

            # 服务端校验真实行为（播放/访问/支付/原生页面），调接口返回成功也不结算
            why = next((v for x, v in EARN_SKIP_TITLE.items() if x in t['title']), None)
            if why:
                seen.add(t['taskId'])
                skipped += 1
                log('[赚金豆] %s %s · %s，跳过' % (tag, title, why))
                continue

            # 直播平台（xbk）任务：鉴权链路未完全打通，直接跳过
            if k in ('10', '13', '11', '12'):
                seen.add(t['taskId'])
                skipped += 1
                log('[赚金豆] %s %s · 直播任务跳过' % (tag, title))
                continue

            try:
                if k == '3':
                    sc.receive(t['rewardId'])
                elif k == '5':
                    sc.open_msg()
                elif k == '6':
                    sc.share()
                else:
                    sc.complete(t['taskId'])
            except Exception as e:
                failed += 1
                # 不加入 seen，下一轮再试
                log('[赚金豆] %s %s ✗ %s' % (tag, title, str(e)[:60]))
                continue

            seen.add(t['taskId'])
            done += 1
            round_done += 1
            time.sleep(1.2)
            now = sc.coin()
            if now is None:
                last = None
                log('[赚金豆] %s %s · 已执行，但余额查询失败' % (tag, title))
                continue
            if last is None:
                last = now
                log('[赚金豆] %s %s ✓（当前 %s 金豆，收益未统计）' % (tag, title, now))
                continue
            gain = now - last
            last = now
            if gain > 0:
                paid += 1
                log('[赚金豆] %s %s ✓ +%d（%s）' % (tag, title, gain, now))
            else:
                log('[赚金豆] %s %s · 未结算（%s）' % (tag, title, now))

        if round_done == 0:
            break

    if before is None or last is None:
        log('[赚金豆] 结束：%d 个到账，余额查询失败，无法统计收益%s%s%s'
            % (done,
               '，%d 个跳过' % skipped if skipped else '',
               '，%d 个出错' % failed if failed else '',
               '，%d 个未结算' % (done - paid) if done - paid else ''))
    else:
        log('[赚金豆] 结束：%d 个到账 +%d 金豆（%s → %s）%s%s%s'
            % (paid, last - before, before, last,
               '，%d 个未结算' % (done - paid) if done - paid else '',
               '，%d 个跳过' % skipped if skipped else '',
               '，%d 个出错' % failed if failed else ''))

def fmt_pool(pool, subset=None):
    """奖品池概率：不同活动 odds 标尺不同（万分比/百万分比），按整池总和归一到百分比"""
    total = sum(float(p.get('odds') or 0) for p in pool or [])
    items = pool if subset is None else subset
    out = []
    for p in items or []:
        o = float(p.get('odds') or 0)
        pct = (o / total * 100) if total else 0
        out.append('%s %s' % (p.get('title'), ('%.4f%%' % pct) if pct < 1 else ('%.2f%%' % pct)))
    return '、'.join(out)

def parse_rates(text):
    """从活动说明里解析「奖品名称：X，...中奖概率：N%」→ {标题: 概率}"""
    rates = {}
    for m in re.finditer(
            r'奖品名称[:：]\s*([^，,<]+?)\s*[，,].*?中奖概率[:：]\s*([\d.]+)\s*%',
            text or '', re.S):
        try:
            rates[m.group(1).strip()] = float(m.group(2)) / 100.0
        except Exception:
            pass
    return rates

def odds_map(pool, rates=None):
    """按奖池顺序返回概率列表：同名奖品不会互相覆盖；优先接口 odds（整池归一），否则用说明文本"""
    total = sum(float(p.get('odds') or 0) for p in pool or [])
    out = []
    for p in pool or []:
        t = str(p.get('title') or '')
        if p.get('odds') is not None and total:
            out.append(float(p['odds']) / total)
        elif rates and t in rates:
            out.append(rates[t])
        else:
            out.append(None)
    return out

def _pool_judge(pool, rates=None, cost=20):
    """统一抽奖判定：有话费 → 抽；无话费 → 金豆中奖率≥门槛且期望不亏才抽"""
    pool = pool or []
    om = odds_map(pool, rates)
    phones, beans = [], []
    for p, r in zip(pool, om):
        t = str(p.get('title') or '')
        if str(p.get('type')) == '1' or '话费' in (str(p.get('winPromotion') or '') + t):
            phones.append(t)
            continue
        m = re.search(r'(\d+(?:\.\d+)?)\s*金豆', t)
        if str(p.get('type')) == '3' or m:
            beans.append((t, r, float(m.group(1)) if m else 0.0))
    if phones:
        return True, '有话费（%s）' % '、'.join(phones)
    if not beans:
        return False, '无话费，也没有金豆奖品'
    if any(r is None for _, r, _ in beans):
        return False, '无话费，金豆中奖率未公开'
    rate = sum(r for _, r, _ in beans)
    ev = sum(r * v for _, r, v in beans)
    net = ev - cost
    msg = ('无话费，金豆中奖率 %.0f%%，毛期望 +%.1f/次（成本 %d，净 %+.1f）'
           % (rate * 100, ev, cost, net))
    if rate >= CFG['wheel_min_bean_rate'] and net >= 0:
        return True, msg
    return False, msg + '，低于门槛'

def pool_decision(pool, rates=None, cost=20):
    """_pool_judge 的包装：CT_WHEEL_REQUIRE_PHONE=false 时无条件抽"""
    ok, why = _pool_judge(pool, rates, cost)
    if not ok and not CFG['wheel_require_phone']:
        return True, why + '，已关闭门槛，强制抽'
    return ok, why

def wheel_daily(mc):
    """日常大转盘：唯一有话费奖品的商城转盘"""
    pool = mc.wheel()
    if not pool:
        log('[转盘] 奖品池读取失败，按规则不抽')
        return 0
    phones = [p for p in pool
              if str(p.get('type')) == '1'
              or '话费' in (str(p.get('winPromotion') or '') + str(p.get('title') or ''))]
    ok, why = pool_decision(pool, cost=mc.cost)
    log('[转盘] 判定：%s → %s' % (why, '抽' if ok else '跳过'))
    if phones:
        log('[转盘] 话费奖品：%s' % fmt_pool(pool, phones))
    if not ok:
        return 0

    ri = mc.check()
    if not ri:
        log('[转盘] 活动信息读取失败（未取到 activityId）')
        return 0
    chance = _as_int(ri.get('chanceCount'))
    log('[转盘] 剩余次数 %s / %s（每次消耗 %s 金豆）'
        % (chance, ri.get('userMaximum'), mc.cost))
    if chance <= 0:
        log('[转盘] 今日次数已用完')
        return 0

    got = 0
    for i in range(min(CFG['wheel_times'], chance)):
        ri = mc.check()
        if not ri:
            log('[转盘] 状态查询失败，停止')
            break
        beans = mc.beans()
        if beans is None:
            log('[转盘] 金豆余额查询失败，停止')
            break
        if _as_int(ri.get('chanceCount')) <= 0:
            log('[转盘] 次数用完')
            break
        if beans < mc.cost:
            log('[转盘] 金豆不足（%s < %s）' % (beans, mc.cost))
            break
        d = mc.lottery()
        if d.get('code') not in ('0', '') or d.get('result') not in ('0', ''):
            log('[转盘] 第 %d 次失败：code=%s result=%s %s'
                % (i + 1, d.get('code'), d.get('result'), d.get('msg') or ''))
            break
        got += 1
        log('[转盘] 第 %d 次：%s%s（剩余 %s 金豆）'
            % (i + 1, d.get('prize'), ' ✅话费' if d.get('is_phone') else '', d.get('beans_after')))
        time.sleep(2)
    return got

def wheel_month(mc):
    """月度大转盘「月月抽好礼」：奖品全是话费，活动开关在服务端（未开放返回 411）"""
    pool = mc.month_wheel()
    if not pool:
        log('[月度转盘] 奖品池为空或读取失败')
        return 0
    cost = getattr(mc, 'month_cost', mc.cost)
    log('[月度转盘] 奖品：%s' % fmt_pool(pool))
    ok, why = pool_decision(pool, cost=cost)
    log('[月度转盘] 判定：%s → %s' % (why, '抽' if ok else '跳过'))
    if not ok:
        return 0
    got = 0
    for i in range(CFG['wheel_times']):
        beans = mc.beans()
        if beans is None:
            log('[月度转盘] 金豆余额查询失败，停止')
            break
        if beans < cost:
            log('[月度转盘] 金豆不足（%s < %s）' % (beans, cost))
            break
        d = mc.month_lottery()
        # 月度转盘没有公开次数，靠 resultCode 判断状态
        rc = d.get('result')
        if d.get('code') != '0':
            log('[月度转盘] 接口异常 code=%s' % d.get('code'))
            break
        if rc == '411':
            log('[月度转盘] 本期未开放（411），跳过')
            break
        if rc == '412':
            log('[月度转盘] 次数已用完')
            break
        if rc == '413':
            log('[月度转盘] 奖品已抢光')
            break
        if rc == '420':
            log('[月度转盘] 金豆不足')
            break
        if rc != '0':
            log('[月度转盘] 第 %d 次未成功（resultCode=%s）%s'
                % (i + 1, rc, d.get('msg') or ''))
            break
        got += 1
        log('[月度转盘] 第 %d 次：%s%s（剩余 %s 金豆）'
            % (i + 1, d.get('prize'), ' ✅话费' if d.get('is_phone') else '', d.get('beans_after')))
        time.sleep(2)
    return got

def wheel_sign(sc):
    """签到大转盘：奖品是 88/188/288 金豆 + 券，20 金豆一次，期望正收益"""
    info = sc.sign_wheel_info()
    if not info.get('ok'):
        log('[签到转盘] 状态查询失败：%s' % info.get('msg'))
        return 0
    left, cost, beans = info['left'], info['cost'], info['beans']
    ok, why = pool_decision(info.get('prizes'), parse_rates(info.get('instructions')), cost)
    log('[签到转盘] 判定：%s → %s' % (why, '抽' if ok else '跳过'))
    if not ok:
        return 0
    log('[签到转盘] 剩余 %d 次，%d 金豆/次，当前 %d 金豆；奖品：%s'
        % (left, cost, beans, '、'.join(str(p.get('title')) for p in info['prizes'])))
    if left <= 0:
        log('[签到转盘] 今日次数已用完')
        return 0

    got = 0
    for i in range(min(CFG['wheel_times'], left)):
        if beans < cost:
            log('[签到转盘] 金豆不足（%d < %d）' % (beans, cost))
            break
        r = sc.sign_wheel_spin()
        if not r['ok']:
            log('[签到转盘] 第 %d 次失败：%s' % (i + 1, r['msg']))
            break
        got += 1
        log('[签到转盘] 第 %d 次：%s%s'
            % (i + 1, r['prize'], ' ✅金豆' if r['type'] == '3' else ''))
        time.sleep(2)
        info = sc.sign_wheel_info()
        if info.get('ok'):
            left = info.get('left', max(0, left - 1))
            beans = info.get('beans', max(0, beans - cost))
        else:
            # 查询失败时按本次消耗估算，避免 beans=0 误判金豆不足
            left = max(0, left - 1)
            beans = max(0, beans - cost)
            log('[签到转盘] 抽奖后状态查询失败：%s（按本次消耗估算）' % info.get('msg'))
    return got

def wheel_welfare(wf):
    """天天有礼大转盘：66/166/266 金豆合计 49%，20 金豆一次，期望 +59 金豆"""
    try:
        wf.login()
    except Exception as e:
        log('[福利转盘] 登录失败：%s' % str(e)[:120])
        return 0

    st = wf.status()
    if not st:
        log('[福利转盘] 状态查询失败')
        return 0
    left, cost, beans = st['left'], st['cost'], st['beans']
    ok, why = pool_decision(st.get('prizes'), parse_rates(st.get('instructions')), cost)
    log('[福利转盘] 判定：%s → %s' % (why, '抽' if ok else '跳过'))
    if not ok:
        return 0
    log('[福利转盘] 剩余 %d 次，%d 金豆/次，当前 %d 金豆' % (left, cost, beans))
    if left <= 0:
        log('[福利转盘] 今日次数已用完')
        return 0
    if beans < cost:
        log('[福利转盘] 金豆不足（%d < %d）' % (beans, cost))
        return 0

    got = 0
    for i in range(CFG['wheel_times']):
        if left <= 0:
            log('[福利转盘] 次数已用完')
            break
        if beans < cost:
            log('[福利转盘] 金豆不足（%d < %d）' % (beans, cost))
            break
        d = wf.submit()
        if not d['ok']:
            log('[福利转盘] 第 %d 次失败：%s' % (i + 1, d['msg'] or '未知原因'))
            break
        got += 1
        log('[福利转盘] 第 %d 次：%s%s'
            % (i + 1, d['prize'], ' ✅金豆' if d['type'] == '9' else ''))
        time.sleep(2)
        st2 = wf.status() or {}
        left = st2.get('left', left - 1)
        beans = st2.get('beans', beans - cost)
    return got

def task_wheel(mc, sc=None):
    n = 0
    try:
        mc.login()
        log('[转盘] 金豆余额 %s' % mc.beans())
        n += wheel_daily(mc)
        n += wheel_month(mc)
    except Exception as e:
        log('[转盘] 商城转盘失败: %s' % str(e)[:120])
    if sc:
        try:
            n += wheel_sign(sc)
        except Exception as e:
            log('[签到转盘] 异常: %s' % str(e)[:120])
    try:
        n += wheel_welfare(Welfare(mc.s, mc.uid))
    except Exception as e:
        log('[福利转盘] 异常: %s' % str(e)[:120])
    if n:
        log('[转盘] 本轮共抽 %d 次' % n)

def claim_yunbao(sc, phase=''):
    """领取当前等级金豆；喂养前后各调用一次，避免升级后低等级奖励永久错过"""
    coin_before = sc.coin()
    try:
        ok, skip, bad, past = sc.yb_claim_level()
    except Exception as e:
        log('[云宝] %s领取异常：%s' % (phase, str(e)[:80]))
        return
    if ok:
        log('[云宝] %s领取等级金豆 %d 项：%s' % (phase, len(ok), '、'.join(ok)))
        coin_after = sc.coin()
        if coin_before is not None and coin_after is not None:
            log('[云宝] 金豆 %s → %s' % (coin_before, coin_after))
        else:
            log('[云宝] 金豆余额查询失败，跳过收益对比')
    if skip:
        log('[云宝] 已领过 %d 项：%s' % (len(skip), '、'.join(skip[:5])))
    if past:
        log('[云宝] 过级未领、不可再领：%s' % '、'.join(past[:4]))
    if bad:
        log('[云宝] 领取失败 %d 项：%s' % (len(bad), '、'.join(bad[:4])))
    if not ok and not skip and not bad and not past:
        log('[云宝] 当前等级无金豆权益')

def task_yunbao(sc):
    try:
        info = sc.yb_info() or {}
    except Exception as e:
        log('[云宝] 状态查询失败：%s' % str(e)[:120])
        info = {}
    ui = (info.get('userInfo') or {})
    lm = ui.get('levelInfoMap') or {}
    log('[云宝] 等级 V%s，成长值 %s/%s' % (lm.get('level'), lm.get('growthValue'), lm.get('fullGrowthCoinValue')))

    # 先领当前等级，再喂养；否则从 V1 升到 V2 后 V1 的 100 金豆会永久错过
    claim_yunbao(sc, '喂养前')

    fed = 0
    if CFG['yunbao_feed'] != 0:
        limit = CFG['yunbao_feed'] if CFG['yunbao_feed'] > 0 else 50
        try:
            for i in range(limit):
                r = sc.yb_food() or {}
                if str(r.get('resoultCode')) == '0':
                    fed += 1
                else:
                    log('[云宝] 停止：%s' % (r.get('resoultMsg') or 'code=%s' % r.get('resoultCode')))
                    break
                time.sleep(1.5)
        except Exception as e:
            log('[云宝] 喂养异常：%s' % str(e)[:120])
        if fed:
            log('[云宝] 喂养 %d 次成功' % fed)
            try:
                info2 = sc.yb_info() or {}
                lm2 = (info2.get('userInfo') or {}).get('levelInfoMap') or {}
                log('[云宝] 当前等级 V%s，成长值 %s/%s'
                    % (lm2.get('level'), lm2.get('growthValue'), lm2.get('fullGrowthCoinValue')))
            except Exception as e:
                log('[云宝] 喂养后状态查询失败：%s' % str(e)[:120])
            # 升级后当前等级变了，再领一次
            claim_yunbao(sc, '喂养后')

# ============================================================
# 主流程
# ============================================================
def run_one(phone, pwd, idx, total):
    """跑单个账号的完整流程"""
    if total > 1:
        log('===== 账号 %d/%d：%s =====' % (idx, total, mask(phone)))
    s = Session()
    try:
        u = login(s, phone, pwd)
        log('登录成功%s' % ('（缓存）' if u.get('cached') else ''))
    except Exception as e:
        log('登录失败: %s' % str(e)[:150])
        return False

    sc = None
    if any(t in CFG['tasks'] for t in ('sign', 'earn', 'yunbao', 'wheel')):
        sc = Sign(s, u['uid'])
        sc.token, sc.user_id = u.get('token', ''), u.get('userId', '')
        try:
            sc.open()
            log('签到域就绪（%s）' % mask(sc.phone))
        except Exception as e:
            log('签到域失败: %s' % str(e)[:120])
            sc = None

    jobs = []
    if 'sign' in CFG['tasks'] and sc:
        jobs.append(('签到', lambda: task_sign(sc)))
    if 'warm_welfare' in CFG['tasks']:
        jobs.append(('暖心福利包', lambda: task_warm_welfare(s, u['uid'])))
    if 'earn' in CFG['tasks'] and sc:
        jobs.append(('赚金豆', lambda: task_earn(sc)))
    if 'wheel' in CFG['tasks']:
        jobs.append(('转盘', lambda: task_wheel(Mall(s, u['uid']), sc)))
    if 'yunbao' in CFG['tasks'] and sc:
        jobs.append(('云宝', lambda: task_yunbao(sc)))
    for name, fn in jobs:
        try:
            fn()
        except Exception as e:
            log('[%s] 异常: %s' % (name, str(e)[:150]))
    return True

def main():
    accts = accounts()
    if not accts:
        log('缺少 CT_PHONE 或 CT_PASSWORD')
        return 2
    log('共 %d 个账号，任务 %s' % (len(accts), ','.join(CFG['tasks'])))

    ok = 0
    for i, (phone, pwd) in enumerate(accts, 1):
        if not pwd:
            log('账号 %s 缺少密码，跳过' % mask(phone))
            continue
        try:
            if run_one(phone, pwd, i, len(accts)):
                ok += 1
        except Exception as e:
            log('账号 %s 异常: %s' % (mask(phone), str(e)[:120]))
        if i < len(accts):
            time.sleep(3)

    log('完成：%d/%d 个账号成功' % (ok, len(accts)))
    notify_summary('中国电信金豆签到：%d/%d 成功' % (ok, len(accts)))
    return 0 if ok == len(accts) else 1

if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
