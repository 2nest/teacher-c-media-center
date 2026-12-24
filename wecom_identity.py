"""Local identity exchange for the media center. Returns only the subject digest, active status and display name for the verified member."""
import hashlib, json, os, re, socket, socketserver, struct, time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request as UrlRequest
SOCKET=os.environ.get('WECOM_SOCKET','/run/tc-media-wecom/id.sock')
SITE_ORIGIN=os.environ.get('SITE_ORIGIN','https://example.com').rstrip('/')
class ClosedRedirect(HTTPRedirectHandler):
    def redirect_request(self,*a,**k): return None
def api(endpoint, params):
    url='https://qyapi.weixin.qq.com/cgi-bin/'+endpoint+'?'+urlencode(params)
    with build_opener(ProxyHandler({}),ClosedRedirect()).open(url, timeout=4) as r:
        return json.loads(r.read(262144))
def api_post(endpoint, params, payload):
    url='https://qyapi.weixin.qq.com/cgi-bin/'+endpoint+'?'+urlencode(params)
    req=UrlRequest(url,data=json.dumps(payload,ensure_ascii=False).encode(),
                headers={'Content-Type':'application/json'})
    with build_opener(ProxyHandler({}),ClosedRedirect()).open(req, timeout=6) as r:
        return json.loads(r.read(262144))
def tag(corp,uid):
    return hashlib.sha256((corp+'\0'+uid).encode()).hexdigest()
class Identity:
    def __init__(self,config):
        self.corp,self.agent,self.secret=config
        assert re.fullmatch(r'[0-9]{1,20}',str(self.agent)) and re.fullmatch(r'[A-Za-z0-9]{8,48}',self.corp) and self.secret
        self.token='';self.expiry=0;self.pause=0;self.error='unavailable'
    def access(self):
        if self.expiry<=time.monotonic():
            if self.pause>time.monotonic():return ''
            self.pause=time.monotonic()+20
            self.error='unavailable'
            data=api('gettoken',dict(corpid=self.corp,corpsecret=self.secret))
            if data.get('errcode')!=0 or not data.get('access_token'):
                return ''
            info=api('agent/get',dict(access_token=data['access_token'],agentid=self.agent))
            if info.get('errcode')==60020:self.error='ip';return ''
            if info.get('errcode')!=0 or str(info.get('agentid'))!=self.agent or info.get('close')!=0:return ''
            self.pause=0
            self.token=data['access_token']
            self.expiry=time.monotonic()+max(1,min(7000,int(data.get('expires_in',7200))-180))
        return self.token
    def send(self,m):
        # WECOM_PUSH_V1: 应用消息文本卡片，仅允许本站链接
        touser,title,desc,url=m.get('touser'),m.get('title'),m.get('description'),m.get('url')
        if not (isinstance(touser,str) and 1<=len(touser)<=128 and not re.search(r'[\s|]',touser)
                and isinstance(title,str) and 1<=len(title)<=128
                and isinstance(desc,str) and len(desc)<=512
                and isinstance(url,str) and re.fullmatch(
                    re.escape(SITE_ORIGIN)+r'/(\?topic=[0-9]+&step=[a-z_]+)?',url)):
            return {'error':'bad-request'}
        payload=dict(touser=touser,msgtype='textcard',agentid=int(self.agent),
                     textcard=dict(title=title,description=desc or title,url=url,
                                   btntxt='打开新媒体运营中心'))
        for n in range(2):
            tok=self.access()
            if not tok:return {'error':self.error}
            data=api_post('message/send',dict(access_token=tok),payload)
            err=data.get('errcode')
            if err in (40014,42001):self.expiry=0;continue
            if err==0:return {'ok':True}
            return {'error':str(err)}
        return {'error':'unavailable'}
    def process(self,m):
        if m=={'op':'config'}:return dict(corp=self.corp,agent=self.agent)
        if m=={'op':'check'}:
            return dict(corp=self.corp,agent=self.agent) if self.access() else {'error':self.error}
        if m.get('op')=='send':return self.send(m)
        if m.get('op')!='login' or not re.fullmatch(r'[A-Za-z0-9._~-]{6,512}',m.get('code','')):return {}
        for n in range(2):
            t=self.access()
            if not t:return {'error':self.error}
            data=api('auth/getuserinfo',dict(access_token=t,code=m['code']))
            err=data.get('errcode')
            if err in (40014,42001):self.expiry=0;continue
            if err==60020:return {'error':'ip'}
            uid=data.get('userid') or data.get('UserId')
            if err!=0 or not isinstance(uid,str) or not uid.strip() or len(uid)>128:return {'error':'denied'}
            member=api('user/get',dict(access_token=t,userid=uid))
            if member.get('errcode')!=0 or member.get('status')!=1 or member.get('userid')!=uid:
                return {'error':'denied'}
            name=member.get('name','')
            if not isinstance(name,str) or name==uid:
                name=''
            return {'subject':tag(self.corp,uid),'active':True,'display':name[:64],'userid':uid}
        return {'error':'unavailable'}
MEDIA_GROUP=os.environ.get('WECOM_MEDIA_CGROUP','0::/system.slice/teacher-c-media-center.service')
def media_peer(pid,uid):
    # systemd DynamicUser names need not be available via NSS on the host.
    # Compare kernel SO_PEERCRED with the live process and exact systemd cgroup.
    if pid<=1 or uid<=0:
        return False
    try:
        proc=Path('/proc')/str(pid)
        group=(proc/'cgroup').read_text().splitlines()
        if MEDIA_GROUP not in group:return False
        status=(proc/'status').read_bytes().splitlines()
        uids=next(line for line in status if line.startswith(b'Uid:')).split()[1:]
        return len(uids)==4 and all(int(x)==uid for x in uids)
    except (StopIteration,OSError,ValueError):
        return False
class Request(socketserver.StreamRequestHandler):
    def handle(self):
        pid,uid,gid=struct.unpack('3i',self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=0 and not media_peer(pid,uid):return
        self.connection.settimeout(3)
        try:
            msg=json.loads(self.rfile.readline(8192))
            if uid==0 and msg!={'op':'check'}:return
            reply=self.server.identity.process(msg)
        except Exception as e:print("[wecom] handler error",type(e).__name__,str(e)[:200],flush=True);reply={'error':'unavailable'}
        self.wfile.write(json.dumps(reply).encode()+b'\n')
class Server(socketserver.UnixStreamServer):
    def handle_error(self,*a):pass
if __name__=='__main__':
    ident=Identity(json.loads((Path(os.environ['CREDENTIALS_DIRECTORY'])/'app').read_text()))
    Path(SOCKET).unlink(missing_ok=True)
    with Server(SOCKET,Request) as server:
        os.chmod(SOCKET,0o666)  # enforce peer credentials and service membership in handle()
        server.identity=ident
        server.serve_forever()
