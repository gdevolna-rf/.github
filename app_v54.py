#!/usr/bin/env python3
"""Local visual catalog and selective downloader for authorized videos."""
# LOAD-V54 · Автор: Еремеев Александр Алексеевич
import argparse, errno, html, json, os, re, secrets, threading, time
import sys, logging, stat, shlex, mimetypes, hmac
from logging.handlers import RotatingFileHandler
import hashlib, http.client, ipaddress, shutil, socket, ssl, subprocess, tempfile
from contextlib import nullcontext
from urllib.parse import urlunsplit
from pathlib import Path
from urllib.parse import urljoin, urlsplit, parse_qs, quote, urlencode
from urllib.request import Request, urlopen
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


MAX_PAGE = 12 * 1024 * 1024
RESERVE = 128 * 1024 * 1024
MORE_LABELS = ('load more', 'show more', 'загрузить ещё', 'загрузить еще', 'показать ещё', 'показать еще')
DIRECT_VIDEO_EXTS = {'mp4', 'm4v', 'mov'}
SEARCH_SITES={'tubesafari':'TubeSafari','xhamster':'xHamster','txxx':'Txxx'}
SEARCH_WORDS=('tickling','czech','gag','orgasm','intensive','submission','abuse',
              'ass','mummified','oiled','bondage','tied')
JOB_TERMINAL={'done','error','cancelled','interrupted'}
JOB_CANCELLABLE={'queued','connecting','downloading'}
DOWNLOAD_SLOTS=2
SUBMISSION_ID=re.compile(r'[0-9a-f]{32}\Z')

EXPAND_CATALOG = r'''async function expandCatalog() {
    const address = location.href.split('#')[0];
    const xhamster = /(?:^|\.)xhamster\.com$/.test(location.hostname);
    const records = new Map();
    const listing = document.implementation.createHTMLDocument('Video catalog snapshot');
    const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
    const more = new Set(__MORE_LABELS__);
    const deadline = Date.now() + 90000;
    let clicks = 0;
    let stop = '';
    function collect() {
        const links = document.querySelectorAll('a[href]');
        for (const link of links) {
            let url;
            try { url = new URL(link.href, location.href); } catch { continue; }
            if (url.protocol !== 'https:' || url.username || url.password) continue;
            const image = link.querySelector('img');
            if (xhamster) {
                const path = url.pathname.replace(/\/$/, '');
                const valid = /^\/(?:videos\/[^/]+-[a-zA-Z0-9]+|movies\/[a-zA-Z0-9]+\/[^/]*\.html|embed\/[a-zA-Z0-9]+)$/.test(path) ||
                    (path === '/xembed.php' && /^\d+$/.test(url.searchParams.get('video') || ''));
                if (!/(?:^|\.)xhamster\.com$/.test(url.hostname) || !valid) continue;
            } else if (url.origin !== location.origin && !image) continue;
            else if (!/\/(?:videos?|watch|clips?)(?:\/|$)/i.test(url.pathname) &&
                !/\.(?:mp4|webm|m4v|mov|m3u8|mpd)$/i.test(url.pathname) &&
                !link.hasAttribute('data-video-id')) continue;
            if (/^\/(?:videos?|watch|clips)\/?$/i.test(url.pathname) && !url.search) continue;
            url.hash = '';
            if (records.has(url.href)) continue;
            const copy = listing.createElement('a');
            copy.href = url.href;
            copy.textContent = link.textContent.trim().slice(0, 350);
            if (link.title) copy.title = link.title.slice(0, 350);
            for (const name of ['aria-label', 'data-video-id']) {
                if (link.hasAttribute(name)) copy.setAttribute(name, link.getAttribute(name).slice(0, 350));
            }
            if (image) {
                const poster = listing.createElement('img');
                for (const name of ['data-src','data-original','data-lazy-src','data-thumb','data-thumbnail','src','data-srcset','srcset','alt']) {
                    if (image.hasAttribute(name)) poster.setAttribute(name, image.getAttribute(name).slice(0, 8192));
                }
                copy.append(poster);
            }
            records.set(url.href, copy);
            listing.body.append(copy);
        }
    }
    function controls() {
        return Array.from(document.querySelectorAll('button, a[href], [role="button"], input[type="button"], div[onclick], [tabindex="0"]')).filter(element => {
            const label = (element.getAttribute('aria-label') || element.value || element.textContent).trim().replace(/\s+/g, ' ').toLowerCase();
            if (!more.has(label) || !element.getClientRects().length || getComputedStyle(element).visibility === 'hidden') return false;
            const href = element.getAttribute('href');
            return !href || href.startsWith('#') || /^javascript:\s*void\s*\(\s*0\s*\)\s*;?$/i.test(href);
        });
    }
    collect();
    const initialWait = Date.now() + 5000;
    while (!records.size && Date.now() < initialWait) { await delay(250); collect(); }
    if (!records.size) throw new Error('В текущей странице нет карточек каталога.');
    while (clicks < 24 && Date.now() < deadline) {
        if (location.href.split('#')[0] !== address) throw new Error('Адрес каталога изменился.');
        const available = controls();
        if (!available.length) break;
        const button = available.find(element => !element.disabled && element.getAttribute('aria-disabled') !== 'true');
        if (!button) { stop = 'Кнопка подгрузки недоступна.'; break; }
        const count = records.size;
        button.scrollIntoView({block: 'center'});
        button.click();
        clicks++;
        const until = Math.min(deadline, Date.now() + 8000);
        do {
            await delay(250);
            if (location.href.split('#')[0] !== address) throw new Error('Адрес каталога изменился.');
            collect();
        } while (records.size === count && Date.now() < until);
        if (records.size === count) {
            stop = 'После нажатия новые карточки не появились.';
            break;
        }
    }
    if (!stop && (clicks === 24 || Date.now() >= deadline) && controls().length) stop = 'Достигнут предел подгрузки.';
    for (const [name, content] of [['video-catalog-origin', address], ['video-catalog-warning', stop]]) {
        if (!content) continue;
        const meta = listing.createElement('meta');
        meta.name = name;
        meta.content = content;
        listing.head.append(meta);
    }
    return {html: '<!doctype html>' + listing.documentElement.outerHTML, count: records.size, clicks, stop};
}'''.replace('__MORE_LABELS__', json.dumps(MORE_LABELS, ensure_ascii=False))


def bookmarklet():
    action = '''async () => {
        if (location.protocol !== 'https:') throw new Error('Откройте каталог HTTPS.');
        if (!confirm('Подгрузить карточки и сохранить каталог в HTML?')) return;
        const result = await expandCatalog();
        const link = document.createElement('a');
        link.download = 'video_catalog_snapshot.html';
        link.href = URL.createObjectURL(new Blob([result.html], {type:'text/html;charset=utf-8'}));
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
        alert('Карточек: ' + result.count + (result.stop ? '\\n' + result.stop : ''));
    }'''
    script = f'void (async () => {{ {EXPAND_CATALOG}; await ({action})(); }})().catch(error => alert(error.message))'
    return 'javascript:' + ' '.join(line.strip() for line in script.splitlines())

def https(url):
    try:
        if not isinstance(url,str) or len(url)>8192 or re.search(r'[\s\x00-\x1f\\]',url): return False
        p=urlsplit(url); host=(p.hostname or '').rstrip('.').lower()
        if p.scheme!='https' or not host or p.username is not None or p.password is not None or p.port not in (None,443): return False
        try: return ipaddress.ip_address(host).is_global
        except ValueError: pass
        host=host.encode('idna').decode('ascii')
        return '.' in host and not host.endswith(('.local','.localhost','.internal','.lan','.home','.test','.invalid')) and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in host.split('.')) and not host.rsplit('.',1)[-1].isdigit()
    except (ValueError,TypeError,UnicodeError): return False

def public_addresses(url):
    if not https(url): raise ValueError('Недопустимый HTTPS-адрес')
    host=urlsplit(url).hostname.encode('idna').decode('ascii')
    infos=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
    if not infos or any(not ipaddress.ip_address(x[4][0].split('%')[0]).is_global for x in infos):
        raise ValueError('Локальные или специальные сетевые адреса запрещены')
    return infos

_REAL_GETADDRINFO=socket.getaddrinfo
_DNS_GUARD={'depth':0}
_DNS_LOCK=threading.Lock()


def _guarded_getaddrinfo(host,*args,**kwargs):
    infos=_REAL_GETADDRINFO(host,*args,**kwargs)
    if _DNS_GUARD['depth']>0 and any(not ipaddress.ip_address(x[4][0].split('%')[0]).is_global for x in infos):
        raise socket.gaierror(socket.EAI_NONAME,'Локальные или специальные сетевые адреса запрещены')
    return infos


socket.getaddrinfo=_guarded_getaddrinfo


class public_dns_only:
    """Пока активен, любое разрешение имени во всех потоках (включая yt-dlp и его
    редиректы) отклоняется, если среди адресов есть локальный или служебный."""
    def __enter__(self):
        with _DNS_LOCK: _DNS_GUARD['depth']+=1
    def __exit__(self,*exc):
        with _DNS_LOCK: _DNS_GUARD['depth']-=1


def xhamster_host(host):
    return bool(host and (host=='xhamster.com' or host.endswith('.xhamster.com')))


def txxx_host(host):
    return bool(host and host.removeprefix('www.') in {'txxx.com','txxx.me','txxx.tube'})


def xhamster_video(url):
    """Return the URL form and its case-sensitive video ID, if applicable."""
    if not https(url): return None
    address=urlsplit(url)
    if not xhamster_host(address.hostname): return None
    path=address.path.rstrip('/')
    for form,pattern in (('video',r'/videos/[^/]+-([a-zA-Z0-9]+)'),
                         ('movie',r'/movies/([a-zA-Z0-9]+)/[^/]*\.html'),
                         ('embed',r'/embed/([a-zA-Z0-9]+)')):
        match=re.fullmatch(pattern,path)
        if match: return form,match[1]
    if path=='/xembed.php':
        ids=parse_qs(address.query).get('video',[])
        if len(ids)==1 and ids[0].isdigit(): return 'legacy embed',ids[0]
    return None


def xhamster_next(base,target):
    """Keep automatically followed pages inside the same public listing."""
    def scope(url):
        path=urlsplit(url).path.rstrip('/')
        path=re.sub(r'/page/\d+$','',path)
        if re.fullmatch(r'/\d+',path): return ''
        if path.count('/')>2 or re.fullmatch(r'/(?:videos|new|best|popular)/\d+',path):
            path=re.sub(r'/\d+$','',path)
        return path
    address=urlsplit(target)
    if not xhamster_host(address.hostname) or xhamster_video(target) or scope(base)!=scope(target): return False
    before=parse_qs(urlsplit(base).query); after=parse_qs(address.query)
    return all(before.get(q)==after.get(q) for q in ('q','query','search','keyword','term'))


def xhamster_row(url):
    form,video_id=xhamster_video(url)
    address=urlsplit(url)
    if form=='video':
        title=address.path.rstrip('/').rsplit('/',1)[-1].rsplit('-',1)[0].replace('-',' ')
    elif form=='movie':
        title=address.path.rstrip('/').rsplit('/',1)[-1][:-5].replace('-',' ')
    else:
        title=f'xHamster · {video_id}'
    return {'url':url,'title':title,'thumb':'','duration':''}


def xhamster_embedded_original(source,base,video_id):
    from bs4 import BeautifulSoup
    soup=BeautifulSoup(source,'html.parser')
    for node in soup.select('link[rel~=canonical][href], meta[property="og:url"][content], a[href]'):
        url=urljoin(base,node.get('href') or node.get('content',''))
        if xhamster_video(url) in (('video',video_id),('movie',video_id)):
            return urlsplit(url)._replace(query='',fragment='').geturl()
    return None


def xhamster_partner_id(url):
    address=urlsplit(url)
    if address.hostname not in ('xh.partners','www.xh.partners'): return None
    match=re.fullmatch(r'/embed/([a-zA-Z0-9]+)/?',address.path)
    return match[1] if match else None


def connect_reason(stage,exc):
    if isinstance(exc,ssl.SSLCertVerificationError): return f'сертификат не прошёл проверку ({exc.verify_message})'
    if isinstance(exc,TimeoutError): return f'нет ответа на этапе {stage} (таймаут)'
    if isinstance(exc,(ConnectionResetError,ssl.SSLEOFError)): return f'соединение разорвано на этапе {stage}'
    if isinstance(exc,ConnectionRefusedError): return 'порт 443 отклонил соединение'
    if exc.errno in (errno.ENETUNREACH,errno.EHOSTUNREACH,errno.EADDRNOTAVAIL,errno.EAFNOSUPPORT): return 'нет сетевого маршрута'
    return f'ошибка на этапе {stage}: {type(exc).__name__}'


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self,host,infos,timeout):
        super().__init__(host,443,timeout=timeout,context=ssl.create_default_context()); self.infos=infos
    def connect(self):
        last=None; reasons=[]; deadline=time.monotonic()+self.timeout
        # IPv4 первым; один «молчащий» адрес не должен съедать всё время.
        ordered=sorted(self.infos,key=lambda item:item[0]!=socket.AF_INET)
        for index,(family,typ,proto,_,addr) in enumerate(ordered):
            remain=deadline-time.monotonic()
            if remain<=0: break
            sock=None; stage='TCP'
            try:
                sock=socket.socket(family,typ,proto)
                sock.settimeout(max(min(4,remain),remain/(len(ordered)-index)))
                sock.connect(addr); stage='TLS'
                self.sock=self._context.wrap_socket(sock,server_hostname=self.host)
                self.sock.settimeout(self.timeout); return
            except OSError as exc:
                last=exc; reasons.append(connect_reason(stage,exc))
                if sock: sock.close()
        message=(f'Не удалось установить HTTPS-соединение с {self.host}: '
                 +('; '.join(dict.fromkeys(reasons)) or 'нет доступных адресов'))
        print(message,flush=True)
        raise OSError(message) from last

class SourceHTTPError(ValueError):
    def __init__(self,status,url):
        self.status=status
        self.url=url
        super().__init__(f'HTTP {status} · {urlsplit(url).hostname}')


def read_page(url, *, follow_external=False, trace=None, referer=None):
    origin=urlsplit(url).hostname; deadline=time.monotonic()+35; seen=set()
    for _ in range(5):
        if url in seen: raise ValueError("Циклическое перенаправление")
        seen.add(url)
        infos=public_addresses(url); p=urlsplit(url)
        remain=deadline-time.monotonic()
        if remain<=0: raise TimeoutError('Превышено время чтения страницы')
        c=PinnedHTTPS(p.hostname.encode('idna').decode('ascii'),infos,min(15,remain))
        try:
            headers={'User-Agent':'Mozilla/5.0 (Mobile) VideoCatalog/5.4','Accept-Encoding':'identity'}
            if referer:
                previous=urlsplit(referer)
                headers['Referer']=(previous._replace(fragment='').geturl() if previous.netloc==p.netloc
                                    else urlunsplit((previous.scheme,previous.netloc,'/','','')))
            c.request('GET',urlunsplit(('', '',p.path or '/',p.query,'')),headers=headers)
            r=c.getresponse()
            if r.status in (301,302,303,307,308):
                location=r.getheader('Location')
                if not location: raise ValueError('Перенаправление без Location')
                target=urljoin(url,location)
                target_host=urlsplit(target).hostname
                same_site=(target_host==origin or (xhamster_host(origin) and xhamster_host(target_host))
                           or (txxx_host(origin) and txxx_host(target_host)))
                if not https(target) or (not follow_external and not same_site): raise ValueError('Непроверенное перенаправление')
                if trace is not None: trace.append(f'{p.hostname} → {urlsplit(target).hostname} (HTTP {r.status})')
                url=target; continue
            if r.status!=200: raise SourceHTTPError(r.status,url)
            mime=(r.getheader('Content-Type','') or '').split(';')[0].strip().lower()
            if follow_external and (mime.startswith(('video/','audio/')) or mime in ('application/vnd.apple.mpegurl','application/x-mpegurl','application/dash+xml','application/octet-stream')):
                return '',url
            if r.getheader('Content-Encoding','identity').lower()!='identity': raise ValueError('Неподдерживаемое сжатие')
            chunks=[]; total=0
            while True:
                if time.monotonic()>deadline: raise TimeoutError('Превышено время чтения страницы')
                chunk=r.read(65536)
                if not chunk: break
                total+=len(chunk)
                if total>MAX_PAGE: raise ValueError('Page too large')
                chunks.append(chunk)
            return b''.join(chunks).decode(r.headers.get_content_charset() or 'utf-8','replace'),url
        finally: c.close()
    raise ValueError('Слишком много перенаправлений')

def check_space(out,required=0):
    if shutil.disk_usage(out).free < RESERVE + max(0,required):
        raise OSError('Недостаточно свободного места (резерв 128 МБ)')

def atomic_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.state-',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(value,f,ensure_ascii=False,allow_nan=False); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def thumbnail_url(node,base):
    keys=('data-src','data-original','data-lazy-src','data-thumb','data-thumbnail',
          'data-image','data-poster','poster','data-srcset','srcset','src')
    for element in (*node.select('img, picture source, video[poster]'),node):
        for key in keys:
            value=element.get(key)
            if not isinstance(value,str) or not value.strip(): continue
            if key.endswith('srcset'): value=next(iter(value.split(',',1)[0].split()),'')
            if not value: continue
            url=urljoin(base,value.strip())
            if https(url) and not re.search(r'/(?:placeholder|transparent|blank|spacer)(?:[-_.]|$)',urlsplit(url).path,re.I):
                return url
    for element in (node,*node.select('[style]')):
        match=re.search(r'''background(?:-image)?\s*:[^;]*?url\(\s*["']?([^"')]+)''',element.get('style',''),re.I)
        if match:
            url=urljoin(base,match[1].strip())
            if https(url): return url
    return ''


def extract(source, base):
    from bs4 import BeautifulSoup
    soup=BeautifulSoup(source,'html.parser'); found={}
    site=urlsplit(base).hostname
    xhamster=xhamster_host(site)
    for a in soup.select('a[href]'):
        url=urljoin(base,a['href']); p=urlsplit(url)
        if not https(url): continue
        img=a.find('img')
        is_video=(xhamster_video(url) if xhamster else bool(re.search(r'/(?:video[s]?|watch|clip[s]?)(?:/|$)',p.path,re.I) or p.path.lower().endswith(('.mp4','.webm','.m4v','.mov','.m3u8','.mpd')) or a.get('data-video-id')))
        if not is_video: continue
        thumb=thumbnail_url(a,base)
        if not thumb and a.parent:
            links=a.parent.find_all('a',href=True,limit=3)
            if len(links)<3 and all(urljoin(base,link['href'])==url for link in links):
                thumb=thumbnail_url(a.parent,base)
        if not xhamster and p.hostname!=site and not (img or thumb): continue
        if p.path.rstrip('/') in ('/videos','/video','/watch','/clips') and not p.query: continue
        url=p._replace(fragment='').geturl()
        title=(a.get('title') or a.get('aria-label') or (img.get('alt') if img else '') or a.get_text(' ',strip=True) or '').strip()
        existing=found.setdefault(url,{'url':url,'title':'','thumb':'','duration':''})
        if title and (not existing['title'] or len(title)>len(existing['title'])): existing['title']=title[:350]
        if thumb and not existing['thumb']: existing['thumb']=thumb
        text=a.get_text(' ',strip=True)
        m=re.search(r'(?<!\d)(?:\d{1,2}:)?\d{1,2}:\d{2}(?!\d)',text)
        if m: existing['duration']=m.group()
    # Also accept explicitly published media elements and structured video metadata.
    def add_media(raw,title='',thumb=''):
        if not isinstance(raw,str) or not raw.strip(): return
        u=urljoin(base,raw.strip()); parts=urlsplit(u)
        if not https(u): return
        if xhamster and not xhamster_video(u): return
        u=parts._replace(fragment='').geturl()
        poster=urljoin(base,thumb) if isinstance(thumb,str) and thumb else ''
        entry=found.setdefault(u,{'url':u,'title':'','thumb':'','duration':''})
        if title and not entry['title']: entry['title']=str(title)[:350]
        if not entry['thumb'] and https(poster): entry['thumb']=poster
    for video in soup.select('video'):
        add_media(video.get('src'),video.get('title'),video.get('poster'))
        for source in video.select('source[src]'):
            add_media(source.get('src'),video.get('title'),video.get('poster'))
    def visit_json(obj):
        if isinstance(obj,list):
            for v in obj: visit_json(v)
        elif isinstance(obj,dict):
            typ=obj.get('@type',[])
            if isinstance(typ,str): typ=[typ]
            if isinstance(typ,list) and any(str(t).rsplit('/',1)[-1]=='VideoObject' for t in typ):
                thumb=obj.get('thumbnailUrl','')
                if isinstance(thumb,list): thumb=next((x for x in thumb if isinstance(x,str)),'')
                if xhamster:
                    for field in ('url','embedUrl','contentUrl'):
                        add_media(obj.get(field),obj.get('name'),thumb)
                else:
                    page=obj.get('url')
                    known=urlsplit(urljoin(base,page))._replace(fragment='').geturl() if isinstance(page,str) else None
                    add_media(known if known in found else obj.get('contentUrl') or obj.get('embedUrl'),obj.get('name'),thumb)
            for v in obj.values():
                if isinstance(v,(dict,list)): visit_json(v)
    for node in soup.select('script[type="application/ld+json"]'):
        try: visit_json(json.loads(node.get_text()))
        except (ValueError,TypeError,RecursionError): pass
    nxt=[]
    for a in soup.select('a[href], link[href]'):
        rel=a.get('rel',[]); label=' '.join((a.get('aria-label') or a.get_text(' ',strip=True)).lower().split())
        provider_next=xhamster and bool(re.fullmatch(r'next(?:[-_][-\w]+)?',a.get('data-page',''),re.I))
        if provider_next or 'next' in rel or label in ('next','next page','следующая','далее','›','»',*MORE_LABELS):
            u=urljoin(base,a['href'])
            u=urlsplit(u)._replace(fragment='').geturl()
            if https(u) and u!=base and (xhamster_next(base,u) if xhamster else urlsplit(u).hostname==site): nxt.append(u)
    dynamic=any(
        ' '.join((x.get('aria-label') or x.get('value') or x.get_text(' ',strip=True)).lower().split()) in MORE_LABELS
        for x in soup.select('button, a[href], [role="button"], input[type="button"], div[onclick], [tabindex="0"]')
    ) and not nxt
    return list(found.values()), list(dict.fromkeys(nxt)), dynamic


def browser_snapshot(url):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError('Для --browser нужен Playwright с Chromium. На телефоне используйте --bookmarklet.') from exc
    public_addresses(url)
    origin=urlsplit(url).hostname
    checked={origin}
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch()
        try:
            context=browser.new_context(accept_downloads=False,service_workers='block')
            def public_request(route):
                request=route.request
                host=urlsplit(request.url).hostname
                if not https(request.url) or request.resource_type in ('image','media','font') or (request.is_navigation_request() and host!=origin):
                    return route.abort()
                if host not in checked:
                    try: public_addresses(request.url)
                    except (OSError,ValueError): return route.abort()
                    checked.add(host)
                route.continue_()
            context.route('**/*',public_request)
            page=context.new_page()
            response=page.goto(url,wait_until='domcontentloaded',timeout=20000)
            if response is None or response.status!=200:
                raise ValueError(f'Браузер: HTTP {response.status if response else "без ответа"}')
            if urlsplit(page.url).hostname!=origin: raise ValueError('Браузер перенаправлен за пределы каталога')
            return page.evaluate('(' + EXPAND_CATALOG + ')()')
        finally:
            browser.close()


def read_snapshot(path):
    from bs4 import BeautifulSoup
    path=Path(path)
    if path.stat().st_size>MAX_PAGE: raise ValueError('HTML превышает 12 МБ')
    source=path.read_text(encoding='utf-8-sig')
    soup=BeautifulSoup(source,'html.parser')
    origin=soup.select_one('meta[name="video-catalog-origin"][content]')
    warning=soup.select_one('meta[name="video-catalog-warning"][content]')
    return source,origin['content'] if origin else None,warning['content'][:300] if warning else None


def collect(url, pages, saved, browser=False, max_pages=30, on_page=None, stop=None):
    start=url
    origin=urlsplit(url)
    if not saved and xhamster_host(origin.hostname) and re.fullmatch(r'/users/[^/]+/?',origin.path):
        start=origin._replace(path=origin.path.rstrip('/')+'/videos',fragment='').geturl()
    todo=[start,*pages]; visited=set(); found={}; warnings=[]
    while todo and len(visited)<max_pages:
        if stop and stop.is_set(): break
        u=todo.pop(0)
        if u in visited: continue
        visited.add(u)
        try:
            if xhamster_video(u):
                rows,nxt,dynamic=[xhamster_row(u)],[],False
                base=u
            elif saved and u==url:
                source,base,warning=saved
                if warning: warnings.append(warning)
                base=base or u
                rows,nxt,dynamic=extract(source,base)
            else:
                source,base=read_page(u)
                rows,nxt,dynamic=([xhamster_row(base)],[],False) if xhamster_video(base) else extract(source,base)
            if stop and stop.is_set(): break
            if dynamic or (browser and not rows and not nxt):
                if browser:
                    try:
                        snapshot=browser_snapshot(base)
                        expanded,_,_=extract(snapshot['html'],base)
                        rows.extend(expanded)
                        if snapshot['stop']: warnings.append(snapshot['stop'])
                        elif dynamic and not snapshot['clicks']: warnings.append('Браузер не нашёл доступную кнопку Load More. Список может быть неполным.')
                        print(f'Нажатий Load More: {snapshot["clicks"]}. Карточек в браузере: {len(expanded)}.',flush=True)
                    except Exception as exc:
                        warnings.append('Не удалось подгрузить карточки в браузере: '+str(exc).splitlines()[0][:300])
                else:
                    warnings.append('Для Load More запустите --browser или сохраните страницу через --bookmarklet.')
            for row in rows:
                video=xhamster_video(row['url'])
                key=('xhamster',video[1]) if video else row['url']
                old=found.setdefault(key,row)
                if video and video[0]=='video' and xhamster_video(old['url'])[0]!='video': old['url']=row['url']
                for k in ('title','thumb','duration'):
                    if not old[k]: old[k]=row[k]
            todo.extend(x for x in nxt if x not in visited)
            print('Страниц:',len(visited),'Видео:',len(found),flush=True)
            if not rows and not nxt and xhamster_host(urlsplit(base).hostname):
                warnings.append('На странице xHamster не найдены ссылки на ролики. Откройте конкретный ролик или подборку с видео.')
            if on_page: on_page(list(found.values()),base,len(visited))
            if todo:
                if stop: stop.wait(1)
                else: time.sleep(1)
        except Exception as e: warnings.append('Не удалось прочитать страницу: '+str(e))
    if len(visited)>=max_pages and any(u not in visited for u in todo): warnings.append(f'Достигнут предел {max_pages} страниц. Его можно изменить через --max-pages.')
    return list(found.values()),list(dict.fromkeys(warnings))


def site_search_url(site, query):
    if site=='tubesafari':
        return 'https://tubesafari.com/search/'+quote(query.replace(' ','-'),safe='')
    if site=='xhamster':
        return 'https://xhamster.com/search?'+urlencode({'q':query})
    return 'https://txxx.com/search/'+quote(query.replace(' ','-'),safe='')+'/'


def search_catalog(site,query,*,browser=False,max_pages=3,on_page=None,stop=None):
    primary=site_search_url(site,query)
    alternatives={
        'tubesafari':'https://tubesafari.com/search/czech-tickling' if query.casefold()=='tickling czech' else None,
        'xhamster':'https://xhamster.com/search/'+quote(query,safe=''),
        'txxx':'https://txxx.com/search/?'+urlencode({'q':query}),
    }
    warnings=[]; last_error=None
    for url in dict.fromkeys(filter(None,(primary,alternatives[site]))):
        if stop and stop.is_set(): break
        try:
            source,base=read_page(url)
        except SourceHTTPError as exc:
            # Любая HTTP-ошибка основного адреса не отменяет попытку запасного.
            last_error=exc
            warnings.append(str(exc))
            continue
        rows,notes=collect(url,[],(source,base,None),browser=browser,max_pages=max_pages,on_page=on_page,stop=stop)
        if rows: return rows,base,notes
        warnings.extend(notes)
    if last_error is not None and not (stop and stop.is_set()) and len(warnings)==sum(isinstance(w,str) and w.startswith('HTTP ') for w in warnings):
        raise last_error  # все адреса ответили ошибкой HTTP — это ошибка поиска, а не пустая выдача
    return [],primary,list(dict.fromkeys(warnings))


def usable_formats(formats):
    return [f for f in formats if not f.get('has_drm') and f.get('format_id') is not None
            and all(f.get(codec)!='none' for codec in ('vcodec','acodec'))
            and (not unknown_codecs(f) or (f.get('ext') in DIRECT_VIDEO_EXTS
                 and f.get('protocol') in ('http','https','m3u8_native')))]


def unknown_codecs(fmt):
    return not fmt.get('vcodec') or not fmt.get('acodec')


class InvalidMedia(ValueError):
    pass


def verify_mp4(file):
    probe=shutil.which('ffprobe')
    if probe:
        try:
            check=subprocess.run([probe,'-v','error','-protocol_whitelist','file','-f','mov',
                                  '-show_entries','stream=codec_type:stream_disposition=attached_pic',
                                  '-of','json',str(file)],capture_output=True,timeout=20,check=True)
            tracks=json.loads(check.stdout)['streams']
            types={t.get('codec_type') for t in tracks if not t.get('disposition',{}).get('attached_pic')}
        except (OSError,NotImplementedError):
            probe=None
        except subprocess.CalledProcessError as exc:
            raise InvalidMedia('Файл не распознан как MP4/MOV') from exc
        except (ValueError,KeyError,subprocess.TimeoutExpired) as exc:
            raise ValueError('Не удалось проверить дорожки скачанного MP4/MOV') from exc
        else:
            if {'video','audio'}<=types: return
            raise InvalidMedia('В скачанном MP4/MOV нет видео или звука')
    if not probe:
        with file.open('rb') as media:
            def boxes(start,end):
                while start+8<=end:
                    media.seek(start)
                    header=media.read(8)
                    size=int.from_bytes(header[:4],'big'); kind=header[4:8]; header_size=8
                    if size==1:
                        size=int.from_bytes(media.read(8),'big'); header_size=16
                    elif size==0:
                        size=end-start
                    if size<header_size or size>end-start:
                        raise InvalidMedia('Повреждён контейнер MP4/MOV')
                    yield kind,start+header_size,start+size
                    start+=size
            # ISO BMFF stores each track's media type in moov/trak/mdia/hdlr.
            def handlers(start,end,path):
                for kind,body,limit in boxes(start,end):
                    if kind!=path[0]: continue
                    if len(path)>1: yield from handlers(body,limit,path[1:])
                    elif limit-body>=12:
                        media.seek(body+8)
                        yield media.read(4)
            size=file.stat().st_size
            has_data=any(kind==b'mdat' and start<end for kind,start,end in boxes(0,size))
            valid=has_data and {b'vide',b'soun'}<=set(handlers(0,size,(b'moov',b'trak',b'mdia',b'hdlr')))
    if not valid: raise InvalidMedia('В скачанном MP4/MOV нет видео или звука')


def tubesafari_player(base, target):
    card=urlsplit(base)
    if card.hostname not in ('tubesafari.com','www.tubesafari.com') or card.path.rstrip('/')!='/video': return False
    ids=parse_qs(card.query).get('id',[])
    if len(ids)!=1: return False
    player=urlsplit(target)
    if xhamster_partner_id(target): return True
    match=re.fullmatch(r'(up|txxx_)([0-9]+)',ids[0])
    if not match: return False
    provider,video_id=match.groups()
    domains={'up':'videoupornia.com','txxx_':'videotxxx.com'}
    return player.hostname in (domains[provider],'www.'+domains[provider]) and player.path.rstrip('/')==f'/embed/{video_id}'


def declared_sources(source, base):
    """Public, explicitly declared video sources. No scripts, tokens or access bypass."""
    from bs4 import BeautifulSoup
    from ipaddress import ip_address
    soup=BeautifulSoup(source,'html.parser')
    found=[]
    def add(raw, kind):
        if not isinstance(raw,str) or not raw.strip(): return
        u=urljoin(base,raw.strip()); p=urlsplit(u)
        if not https(u): return
        host=p.hostname.lower().rstrip('.')
        if '.' not in host or host.endswith(('.local','.localhost','.internal','.lan')): return
        try:
            if not ip_address(host).is_global: return
        except ValueError: pass
        u=p._replace(fragment='').geturl()
        if u==base: return
        if kind in ('Original source link','TubeSafari embed'):
            if kind=='TubeSafari embed' and (u,'Original source link') in found: return
            found[:]=[v for v in found if v[0]!=u]
            found.insert(0,(u,kind))
        elif all(v[0]!=u for v in found): found.append((u,kind))
    for node in soup.select('video[src], video source[src]'):
        add(node.get('src'),'HTML video')
    def visit(obj, depth=0):
        if depth>20: return
        if isinstance(obj,list):
            for v in obj: visit(v,depth+1)
        elif isinstance(obj,dict):
            typ=obj.get('@type',[])
            if isinstance(typ,str): typ=[typ]
            if isinstance(typ,list) and any(str(x).rsplit('/',1)[-1]=='VideoObject' for x in typ):
                add(obj.get('contentUrl'),'VideoObject contentUrl')
                add(obj.get('embedUrl'),'VideoObject embedUrl')
            for v in obj.values():
                if isinstance(v,(dict,list)): visit(v,depth+1)
    for node in soup.select('script[type="application/ld+json"]'):
        try: visit(json.loads(node.get_text()))
        except (ValueError,TypeError,RecursionError): pass
    for node in soup.select('meta[content]'):
        name=(node.get('property') or node.get('name') or node.get('itemprop') or '').lower()
        if name in ('og:video','og:video:url','og:video:secure_url','contenturl','embedurl'):
            add(node.get('content'),name)
    for node in soup.select('iframe[src], iframe[data-src], iframe[data-lazy-src]'):
        raw=next((node.get(key,'') for key in ('src','data-src','data-lazy-src')
                  if node.get(key) and https(urljoin(base,node[key].strip()))),'')
        if not raw: continue
        target=urljoin(base,raw.strip())
        xh=xhamster_video(target)
        if https(target) and tubesafari_player(base,target):
            add(target,'TubeSafari embed')
        elif (xh and xh[0] in ('embed','legacy embed')) or node.get('itemprop')=='embedUrl' or node.has_attr('allowfullscreen'):
            add(raw,'Public embed')
    for node in soup.select('a[href]'):
        labels={' '.join(v.lower().split()) for v in (node.get_text(' ',strip=True),node.get('aria-label') or '',node.get('title') or '')}
        if labels.intersection(('original video','original source','watch original','source video','watch on original site','visit original site','go to original video','view original video','watch at source','оригинал видео','оригинальный источник','смотреть оригинал','перейти к оригиналу','смотреть на сайте источника')):
            add(node.get('href'),'Original source link')
    return found[:8]


def unsupported(error):
    return bool(re.search(r'unsupported url|no video formats found|no video could be found',str(error),re.I)) and not access_restricted(error)


def access_restricted(error):
    return bool(re.search(r'\bHTTP(?: Error)? (?:401|403|429)\b|\bdrm\b|login|sign in|captcha|paywall|access denied|private video|geo.restrict|age.verification|premium users only|members only',str(error),re.I))


PLAYER_ADDRESS=re.compile(r'/(?:videos?[/\-]|embed/)([0-9]+)(?:/[^/]+)?/?\Z')
PLAYER_HOSTS={'txxx.me','txxx.com','txxx.tube','upornia.com','upornia.tube'}


def source_page(url):
    if not https(url): return None
    address=urlsplit(url)
    video=xhamster_video(url)
    if video:
        query=f'video={video[1]}' if video[0]=='legacy embed' else ''
        return address._replace(query=query,fragment='').geturl()
    if address.hostname.removeprefix('www.') not in PLAYER_HOSTS or not PLAYER_ADDRESS.fullmatch(address.path): return None
    return address._replace(query='',fragment='').geturl()


class SourceError(ValueError):
    def __init__(self,message,url):
        self.source_url=source_page(url)
        super().__init__(message)


def extractor_key(ydl,url):
    video=xhamster_video(url)
    if video:
        if video[0]=='embed':
            from yt_dlp.extractor.xhamster import XHamsterIE
            if XHamsterIE.suitable(url): return 'XHamster'

            class XHamsterPublicEmbedIE(XHamsterIE):
                # Reuse the site's public player parser on its published embed URL.
                _VALID_URL=r'https://(?:[^/?#]+\.)?xhamster\.com/embed/(?=(?P<display_id>[a-zA-Z0-9]+)(?:[/?#]|$))(?P<id>[a-zA-Z0-9]+)'

            ydl.add_info_extractor(XHamsterPublicEmbedIE())
            return XHamsterPublicEmbedIE.ie_key()
        return {'video':'XHamster','movie':'XHamster','legacy embed':'XHamsterEmbed'}.get(video[0])
    if urlsplit(url).hostname not in ('txxx.me','www.txxx.me') or not source_page(url): return None
    from yt_dlp.extractor.txxx import TxxxIE
    if TxxxIE.suitable(url): return 'Txxx'

    class TxxxMeIE(TxxxIE):
        _VALID_URL=r'https://(?:www\.)?(?P<host>txxx\.me)/(?:videos?[/\-]|embed/)(?P<id>[0-9]+)(?:/(?P<display_id>[^/?#]+))?'

    ydl.add_info_extractor(TxxxMeIE())
    return TxxxMeIE.ie_key()


def resolve_source(url, *, downloader=None):
    """Resolve public catalog navigation first, then inspect the selected source.

    No browser impersonation, hidden endpoints or retry after access denial.
    Only explicitly published sources or normal HTTPS redirects are followed.
    """
    import yt_dlp
    opts={'quiet':True,'no_warnings':True,'noplaylist':True,'socket_timeout':20,'retries':1,'skip_download':True,'allow_unplayable_formats':False,'enable_file_urls':False,'format':'best'}
    trace=[]; visited=set(); initial=url; current=url
    def inspect(u):
        public_addresses(u)
        video=xhamster_video(u)
        if video and video[0]=='legacy embed': u=source_page(u)
        with (nullcontext(downloader) if downloader is not None else yt_dlp.YoutubeDL(opts)) as ydl:
            key=extractor_key(ydl,u)
            if key=='TxxxMe': trace.append('txxx.me (экстрактор Txxx)')
            try: info=ydl.extract_info(u,download=False,ie_key=key)
            except Exception as exc:
                if key!='XHamsterPublicEmbed' or access_restricted(exc): raise
                trace.append('xHamster: публичный плеер → проверка HTML5')
                try: info=ydl.extract_info(u,download=False,ie_key='Generic')
                except Exception as generic_error:
                    if access_restricted(generic_error): raise
                    short=str(exc).split('; please report')[0].strip()
                    raise ValueError(f'Встроенный плеер: {short}. {page_report(u)} · Generic: {str(generic_error).split("; please report")[0].strip()[:160]}') from generic_error
        if not info or info.get('_type') in ('playlist','multi_video'): raise ValueError('Ожидался отдельный ролик')
        if not usable_formats(info.get('formats') or [info]): raise ValueError('Нет форматов с видео и звуком без DRM')
        path=urlsplit(u).path
        player=PLAYER_ADDRESS.fullmatch(path) if source_page(u) else None
        expected=video[1] if video else player.group(1) if player else None
        if expected and str(info.get('id'))!=expected:
            raise ValueError('Источник вернул другой идентификатор ролика')
        return info
    def walk(u, depth=0, referer=None):
        nonlocal current
        if depth>=4 or u in visited: raise ValueError('Слишком много переходов или циклическая ссылка')
        visited.add(u)
        source,base=read_page(u,follow_external=True,trace=trace,referer=referer)
        current=base
        initial_video=xhamster_video(u)
        final_video=xhamster_video(base)
        partner_id=xhamster_partner_id(u)
        if base!=u:
            if base in visited: raise ValueError('Циклическая ссылка')
            visited.add(base)
            requested=PLAYER_ADDRESS.fullmatch(urlsplit(u).path)
            final=PLAYER_ADDRESS.fullmatch(urlsplit(base).path) if source_page(base) else None
            if requested and final and requested.group(1)!=final.group(1):
                raise ValueError('Перенаправление ведёт к другому ролику')
            if (initial_video or partner_id) and source and not final_video:
                raise ValueError('xHamster перенаправил ссылку на страницу без выбранного ролика')
            expected_id=initial_video[1] if initial_video else partner_id
            if expected_id and final_video and expected_id!=final_video[1]:
                raise ValueError('xHamster перенаправил ссылку на другой ролик')
        if final_video and final_video[0] in ('embed','legacy embed') and source:
            original=xhamster_embedded_original(source,base,final_video[1])
            if original:
                trace.append('xHamster: встроенный плеер → страница ролика')
                return walk(original,depth+1,base)
        candidates=declared_sources(source,base) if source else []
        if final_video and final_video[0]=='embed':
            media=[v for v,k in candidates if k in ('HTML video','VideoObject contentUrl','og:video','og:video:url','og:video:secure_url','contenturl')
                   and urlsplit(v).path.lower().endswith(('.mp4','.m4v','.mov','.m3u8'))]
            if len(media)==1:
                trace.append('xHamster: встроенный плеер → опубликованный медиафайл')
                return walk(media[0],depth+1,base)
        originals=[(v,k) for v,k in candidates if k=='Original source link']
        if len(originals)>1: raise ValueError('Несколько оригинальных ссылок: источник неоднозначен')
        if originals:
            candidate,kind=originals[0]
            trace.append(f'{urlsplit(base).hostname} → {urlsplit(candidate).hostname} (открытая ссылка на оригинал)')
            return walk(candidate,depth+1,base)
        players=[v for v,k in candidates if k=='TubeSafari embed']
        if len(players)>1: raise ValueError('В карточке несколько ссылок на плеер одного ролика')
        if players:
            candidate=players[0]
            trace.append(f'{urlsplit(base).hostname} → {urlsplit(candidate).hostname} (плеер карточки)')
            return walk(candidate,depth+1,base)
        try:
            return base,inspect(base),' → '.join(trace) if trace else 'Прямой источник'
        except Exception as first:
            if not unsupported(first): raise
            if len(candidates)!=1:
                raise ValueError('Оригинальный источник не указан однозначно' if candidates else 'Unsupported URL: открытый оригинальный источник не найден') from first
            candidate,kind=candidates[0]
            trace.append(f'{urlsplit(base).hostname} → {urlsplit(candidate).hostname} ({kind})')
            return walk(candidate,depth+1,base)
    try:
        with public_dns_only(): return walk(url)
    except Exception as exc:
        route='; '.join(trace) or (urlsplit(initial).hostname or 'неизвестный адрес')
        final_url=exc.url if isinstance(exc,SourceHTTPError) else current
        message=str(exc)
        if isinstance(exc,SourceHTTPError) and exc.status==410:
            message='HTTP 410: ресурс удалён или больше недоступен по этому адресу. Повторный запуск обычно не помогает.'
        if re.search(r'\bHTTP(?: Error)? 403\b',message,re.I):
            message=f'Сайт-источник отклонил запрос (HTTP 403). {message}'
        raise SourceError(f'Маршрут: {route}. {message}',final_url) from exc


def probe_formats(url, resolved=None):
    source,info,kind=resolved or resolve_source(url)
    result=[]; seen=set()
    for f in reversed(usable_formats(info.get('formats') or [info])):
        fid=str(f['format_id'])
        if fid in seen: continue
        seen.add(fid)
        size=f.get('filesize') or f.get('filesize_approx')
        result.append({'id':fid,'label':format_label(f)+(f" · {f['fps']} fps" if f.get('fps') else '')+(f" · {'≈' if not f.get('filesize') else ''}{size/1048576:.1f} МБ" if isinstance(size,(int,float)) and size>0 else '')})
    if not result: raise ValueError('Нет форматов с видео и звуком без DRM')
    return result


def choose_format(formats,quality):
    usable=usable_formats(formats)
    if quality.startswith('id:'):
        return next((f for f in usable if str(f['format_id'])==quality[3:]),None)
    if quality!='best':
        cap=int(quality)
        usable=[f for f in usable if 0<format_height(f)<=cap]
    if not usable: return None
    # Highest resolution first; MP4 only breaks ties.
    return max(enumerate(usable),key=lambda pair: (format_height(pair[1]),pair[1].get('ext')=='mp4',pair[0]))[1]


def format_height(fmt):
    height=fmt.get('height')
    if isinstance(height,(int,float)) and height>0: return height
    match=re.fullmatch(r'([1-9][0-9]{1,3})p',str(fmt.get('format_id')),re.I)
    return int(match.group(1)) if match else 0


def format_label(f):
    height=format_height(f)
    return ' · '.join(str(x) for x in [f'{height:g}p' if height else 'разрешение неизвестно',f.get('ext'),f.get('protocol'),'дорожки проверяются после загрузки' if unknown_codecs(f) else ''] if x)


class DownloadCancelled(Exception):
    pass


def download(urls,out,report,update=None,quality='best',sources=None,should_cancel=None):
    import yt_dlp
    out.mkdir(parents=True,exist_ok=True)
    failures=[]; cancelled=0
    for i,url in enumerate(urls):
        selected=quality[i] if isinstance(quality,list) else quality
        def emit(**kw):
            if update: update(i,kw)
        def check_cancelled():
            if should_cancel and should_cancel(i): raise DownloadCancelled()
        if should_cancel and should_cancel(i):
            cancelled+=1
            emit(status='cancelled',error='')
            continue
        emit(status='connecting',percent=None,error='',format='',available='',source_url=None)
        report(f'Обработка {i+1} из {len(urls)}')
        finished_paths=[]; last_space=[0.]
        def hook(d):
            check_cancelled()
            if d.get('status')=='downloading':
                if time.monotonic()-last_space[0]>2:
                    check_space(out); last_space[0]=time.monotonic()
                done=d.get('downloaded_bytes') or 0
                total=d.get('total_bytes') or d.get('total_bytes_estimate')
                emit(status='downloading',percent=min(99.9,100*done/total) if total else None,downloaded=done,total=total,speed=d.get('speed'),eta=d.get('eta'),estimated=not bool(d.get('total_bytes')))
            elif d.get('status')=='finished':
                if d.get('filename'): finished_paths.append(d['filename'])
                emit(status='finalizing',percent=None)
        class Logger:
            def debug(self,msg):
                if 'has already been recorded in the archive' in msg or 'has already been downloaded' in msg:
                    emit(skipped=True)
            def warning(self,msg):
                print('Warning:',msg,flush=True)
                emit(warning=str(msg)[:500])
            def error(self,msg):
                print('Error:',msg,flush=True)
                emit(error=str(msg)[:1000])
        def selector(ctx):
            check_cancelled()
            formats=ctx.get('formats') or []
            available=list(dict.fromkeys(format_label(f) for f in reversed(usable_formats(formats))))
            emit(status='connecting',available='; '.join(available[:12]))
            chosen=choose_format(formats,selected)
            if chosen is None:
                emit(error='Выбранный формат больше недоступен. Обновите список форматов; автоматической замены нет.')
                return
            size=chosen.get('filesize') or chosen.get('filesize_approx') or 0
            check_space(out, int(size) if isinstance(size,(int,float)) and 0<size<10**15 else 0)
            emit(format=format_label(chosen))
            yield chosen
        origin_id=hashlib.sha256(url.encode('utf-8')).hexdigest()[:12]
        opts={'outtmpl':str(out).replace('%','%%')+os.sep+f'%(title).100B_%(id)s_%(format_id)s_{origin_id}.%(ext)s','format':selector,'noplaylist':True,'continuedl':True,'overwrites':False,'retries':2,'fragment_retries':2,'socket_timeout':30,'restrictfilenames':True,'progress_hooks':[hook],'logger':Logger(),'quiet':True,'allow_unplayable_formats':False,'enable_file_urls':False,'hls_prefer_native':True}
        actual=None
        try:
            check_cancelled()
            check_space(out)
            with yt_dlp.YoutubeDL(opts) as ydl:
                actual,info,route=resolve_source(url,downloader=ydl)
                check_cancelled()
                previous=(sources or {}).get(url)
                if selected.startswith('id:') and sources is not None and previous!=actual: raise ValueError('Источник не подтверждён заново. Обновите форматы и выберите качество.')
                emit(source=urlsplit(actual).hostname,source_kind=route)
                with public_dns_only(): ydl.process_ie_result(info,download=True)
            check_cancelled()
            valid=[]
            for name in finished_paths:
                file=Path(name).resolve()
                if file.is_relative_to(out.resolve()) and file.is_file() and file.stat().st_size>0: valid.append(file)
            if not valid: raise RuntimeError('Перенос завершён, но готовый файл не подтверждён. Проверьте папку сохранения.')
            file=valid[-1]
            if file.suffix.lower().lstrip('.') in DIRECT_VIDEO_EXTS:
                try: verify_mp4(file)
                except InvalidMedia as exc:
                    rejected=file.with_name(file.name+'.invalid-'+secrets.token_hex(4))
                    try: file.rename(rejected)
                    except OSError: rejected=file
                    raise ValueError(f'{exc}. Файл для проверки: {rejected.name}') from exc
            emit(status='done',percent=100,error='',file=file.name,filesize=file.stat().st_size)
        except Exception as e:
            if isinstance(e,DownloadCancelled) or (should_cancel and should_cancel(i)):
                cancelled+=1
                emit(status='cancelled',error='')
                continue
            failures.append(url)
            address=e.source_url if isinstance(e,SourceError) else source_page(actual)
            emit(status='error',error=str(e)[:1000],source_url=address)
            report(f'Ошибка {i+1}: {e}')
    if failures:
        with (out/'failed.txt').open('a',encoding='utf-8') as f: f.write(time.strftime('%Y-%m-%d %H:%M:%S')+'\n'+'\n'.join(failures)+'\n')
    report(f'Очередь обработана. Успешно: {len(urls)-len(failures)-cancelled} из {len(urls)}. Ошибок: {len(failures)}. Отменено: {cancelled}. Папка: {out}')
    return len(failures)


def default_output_dir():
    # a-Shell may expose Documents itself as HOME. Avoid Documents/Documents.
    home=Path.home().resolve()
    return (home if home.name=='Documents' else home/'Documents')/'Скачано'


def storage_config():
    return Path.home()/'Documents'/'.video_downloader'/'storage.json'


def selected_output(explicit=None):
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    cfg=storage_config()
    if not cfg.exists(): return default_output_dir().resolve()
    value=json.loads(cfg.read_text(encoding='utf-8'))
    path=value.get('folder') if isinstance(value,dict) else None
    if not isinstance(path,str) or not Path(path).is_absolute():
        raise ValueError('Некорректная сохранённая папка. Выберите папку через pickFolder и задайте --out заново.')
    path=Path(path).resolve()
    if not path.is_dir():
        raise OSError('Сохранённая папка недоступна. Повторите pickFolder и --out.')
    return path


def verify_storage(out):
    out.mkdir(parents=True,exist_ok=True)
    check_space(out)
    with tempfile.NamedTemporaryFile(prefix='.storage-test-',dir=out) as f:
        value=b'local-storage-check'
        f.write(value); f.flush(); os.fsync(f.fileno()); f.seek(0)
        if f.read()!=value: raise OSError('Не удалось проверить запись в папку')


def local_file(out,name,expected=None):
    if not isinstance(name,str) or not name or Path(name).name!=name or name in ('.','..') or '\x00' in name:
        raise ValueError('Некорректное имя файла')
    if Path(name).suffix.lower() not in ('.mp4','.m4v','.mov','.webm','.mkv','.avi','.ts'):
        raise ValueError('Формат файла не поддерживается для экспорта')
    root=Path(out).resolve(); path=root/name
    if path.is_symlink() or path.resolve().parent!=root: raise ValueError('Недопустимый путь')
    st=path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size<=0 or (type(expected) is int and expected>0 and st.st_size!=expected):
        raise ValueError('Файл отсутствует, пуст или изменён')
    return path,st.st_size


def byte_range(header,size):
    """None — отдать целиком, () — диапазон невыполним, иначе (начало, конец)."""
    match=re.fullmatch(r'bytes=([0-9]{0,18})-([0-9]{0,18})',header or '')
    if not match or match.groups()==('',''): return None
    first,last=match.groups()
    if not first:
        return (max(0,size-int(last)),size-1) if int(last) else ()
    start=int(first)
    if start>=size: return ()
    end=min(int(last),size-1) if last else size-1
    return (start,end) if end>=start else None


def files_folder_url(out):
    # Display the real folder; iOS deep links are not a supported folder picker.
    return str(Path(out).resolve())


def render(rows,warnings,token='',view=None,revision=0,search_state=None,*,out=None):
    def script_data(value):
        return json.dumps(value,ensure_ascii=False).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    values={'__DATA__':script_data(rows),'__WARN__':html.escape(' '.join(warnings)),'__TOKEN__':token,
            '__VIEW__':script_data(list(range(len(rows))) if view is None else view),'__REVISION__':str(revision),
            '__SITES__':script_data(SEARCH_SITES),'__WORDS__':script_data(SEARCH_WORDS),
            '__SEARCH_STATE__':script_data(search_state or {'phase':'idle'}),
            '__FILES_FOLDER__':script_data(files_folder_url(out) if token and out is not None else ''),
            '__FILES_FOLDER_NAME__':script_data(Path(out).name if out is not None else '')}
    return re.sub('|'.join(values),lambda m:values[m.group()],TEMPLATE)


TEMPLATE='''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer"><title>Video Catalog V5.4</title><style>
*{box-sizing:border-box}body{margin:0;background:#111827;color:#f8fafc;font:15px system-ui,sans-serif}main{max-width:900px;margin:auto;padding:16px 12px 190px}h1{font-size:23px;margin:0 0 10px}p{color:#cbd5e1}input[type=search]{width:100%;padding:12px;border:1px solid #475569;background:#1f2937;color:white;border-radius:12px;font:inherit}button{border:0;border-radius:10px;padding:12px;background:#334155;color:white;font:inherit;cursor:pointer}button.primary{background:#087f5b}button:disabled{opacity:.5}.tools{display:flex;gap:8px;align-items:center;margin:12px 0;flex-wrap:wrap}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.tile{position:relative;background:#1f2937;border:2px solid transparent;border-radius:12px;overflow:hidden;cursor:pointer}.tile:has(input:checked){border-color:#34d399}.pic{aspect-ratio:16/9;background:#334155;display:grid;place-items:center;position:relative}.thumbstatus{text-align:center;padding:8px;font-size:12px;max-width:85%;overflow-wrap:anywhere}.pic img{position:absolute;width:100%;height:100%;object-fit:cover}.pic input{position:absolute;z-index:2;left:8px;top:8px;width:24px;height:24px;accent-color:#059669}.dur{position:absolute;right:5px;bottom:5px;background:#111827cc;padding:3px 6px;border-radius:5px;font-size:12px}.name{padding:9px;font-size:13px;overflow-wrap:anywhere;min-height:44px}.bar{position:fixed;bottom:0;left:0;right:0;background:#111827f5;padding:12px max(12px,env(safe-area-inset-right)) calc(12px + env(safe-area-inset-bottom));border-top:1px solid #334155}.inside{max-width:900px;margin:auto;display:flex;gap:8px;flex-wrap:wrap;align-items:center}.inside button{flex:1}.status{width:100%;font-size:12px;color:#cbd5e1;overflow-wrap:anywhere}.warn{color:#fbbf24;font-size:13px}.count{margin-left:auto}.formatctl{padding:0 9px 10px;display:grid;gap:6px}.formatctl select,.formatctl button{width:100%;min-width:0;background:#111827;color:white;border:1px solid #475569;border-radius:8px;padding:8px;font:inherit;font-size:12px}.formatctl small{font-size:11px;color:#cbd5e1;overflow-wrap:anywhere}.formatctl button:disabled{opacity:.5}@media(min-width:650px){.grid{grid-template-columns:repeat(3,minmax(0,1fr))}}.queuehead{display:flex;align-items:center;gap:8px;margin:12px 0}.queuehead strong{flex:1}.queuehead button{padding:7px 13px}.queue{display:flex;overflow-x:auto;gap:10px;scroll-snap-type:x mandatory;padding-bottom:8px;overscroll-behavior-x:contain}.job{flex:0 0 154px;scroll-snap-align:start;background:#1f2937;border:1px solid #475569;border-radius:12px;padding:8px;min-width:0}.job img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:7px}.jobtitle{font-size:12px;line-height:1.3;min-height:32px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;margin:5px 0}.jobline{display:flex;justify-content:space-between;font-size:12px;gap:3px}.job progress{width:100%;height:8px;accent-color:#34d399}.jobdetail{font-size:11px;color:#cbd5e1;overflow-wrap:anywhere;white-space:pre-wrap}.jobdetail.error{color:#fca5a5}.conn{font-size:12px;color:#fbbf24} [hidden]{display:none!important}.confirm-backdrop{position:fixed;inset:0;z-index:1000;background:#0009;display:grid;place-items:center;padding:20px}.confirm-panel{width:100%;max-width:380px;background:#1f2937;border:1px solid #475569;border-radius:16px;padding:20px;box-shadow:0 12px 40px #0006}.confirm-panel h2{margin:0 0 12px;font-size:19px}.confirm-actions{display:flex;gap:10px;margin-top:16px}.confirm-actions button{flex:1}.confirm-panel p{line-height:1.5}.formatctl small.unsupported{color:#fbbf24} #manager{position:sticky;top:0;background:#111827;z-index:5;padding:4px 0}.jobdetail{max-height:150px;overflow:auto}.jobdetail.error{max-height:none;overflow:visible}.job{align-self:start}.bar{z-index:6}
.site-search{border:1px solid #334155;background:#182235;border-radius:16px;padding:14px;margin:12px 0 16px}
.site-search h2{margin:0 0 12px;font-size:19px}.site-picks{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:0 0 11px}
.site-picks button,.query-word{border:1px solid #3c516a;background:#202e44;color:#e5edf7;padding:8px 7px;min-height:36px;font-size:13px;font-weight:600}
.site-picks button[aria-pressed=true],.query-word[aria-pressed=true]{background:#153a37;border-color:#50c3ab;color:#c3f6e8}
.site-query{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:7px}.site-query input{min-width:0;width:100%;padding:10px 11px;border:1px solid #475569;border-radius:10px;background:#111827;color:#fff;font:inherit}.site-query button{background:#087f5b;min-width:80px}
.site-search h3{margin:13px 0 7px;color:#cbd5e1;font-size:12px;font-weight:650}
.query-words{display:flex;flex-wrap:wrap;gap:6px}.query-word{min-height:40px;padding:7px 10px;border-radius:999px;font-size:13px}
.site-search-result{margin:8px 0 0;color:#aabed2;font-size:12px}.site-search-result:empty{display:none}.site-search-result a{color:#8ed8ca}
.search-stop{margin-top:8px;padding:8px 12px;font-size:13px;border:1px solid #53627a}.more-rows{display:block;margin:12px auto}
.site-query input,input[type=search]{font-size:16px}
.job{position:relative;padding-top:12px}.jobtitle{padding-right:34px}.job-remove{position:absolute;top:3px;right:3px;z-index:1;display:grid;place-items:center;width:40px;height:40px;padding:0;border:1px solid #71829a;border-radius:10px;background:#1a2537;color:#e5edf7;font-size:24px;line-height:1}.job-remove:focus-visible{outline:2px solid #6fe2cb;outline-offset:1px}.job-remove:active{background:#46303b}
.job-folder[hidden],.job-folder-hint[hidden]{display:none!important}.job-folder{display:flex;align-items:center;justify-content:center;gap:6px;min-height:44px;margin-top:8px;padding:7px 5px;border:1px solid #53627a;border-radius:8px;color:#b9dafd;background:#26364b;text-decoration:none;text-align:center;font-size:12px;line-height:1.3}.job-folder:focus-visible{outline:2px solid #93c5fd;outline-offset:2px}.job-folder:active{background:#364d68}.job-folder-hint{margin:4px 0 0;font-size:10px;color:#cbd5e1;overflow-wrap:anywhere}

.job-file-actions[hidden],.jobdetail[hidden]{display:none!important}.job-file-actions{margin-top:8px;border-top:1px solid #3c4a60;padding-top:7px}.job-file-actions summary{cursor:pointer;color:#b9dafd;min-height:36px;padding:8px 0;font-size:13px;font-weight:600;overflow-wrap:anywhere}.job-file-actions summary:focus-visible{outline:2px solid #93c5fd;outline-offset:2px}.job-file-actions textarea{background:#111827;color:#e5edf7;border:1px solid #53627a;border-radius:8px;padding:8px;font:12px system-ui,sans-serif;resize:vertical;max-width:100%}
</style></head><body><main><h1>Video Catalog <small>V5.4</small></h1><section class="site-search" id="siteSearch" aria-labelledby="siteSearchTitle" hidden>
<h2 id="siteSearchTitle">Поиск по сайтам</h2><div class="site-picks" id="sitePicks" role="group" aria-label="Сайт поиска"></div>
<div class="site-query"><input id="siteQuery" spellcheck="false" autocorrect="off" maxlength="150" placeholder="Поисковый запрос" aria-label="Поисковый запрос" enterkeyhint="search"><button id="submitSiteSearch" type="button">Найти</button></div>
<h3 id="queryWordsTitle">Собрать запрос</h3><div class="query-words" id="queryWords" role="group" aria-labelledby="queryWordsTitle"></div>
<p class="site-search-result" id="siteSearchResult" role="status"></p><button id="stopSearch" class="search-stop" type="button" hidden>Остановить поиск</button></section><p id="total"></p><p class="warn">__WARN__</p><section id="manager" hidden><div class="queuehead"><strong id="summary">Загрузки</strong><button id="prev" aria-label="Влево">‹</button><button id="next" aria-label="Вправо">›</button></div><div id="queue" class="queue"></div><div id="connectionPanel" hidden><p class="conn" id="connection" role="status" aria-live="polite"></p><button id="reconnect" type="button">Проверить связь</button> <a id="reloadPanel" href="/" hidden style="color:#93c5fd">Обновить сессию</a><p class="conn" id="connectionHelp"></p></div><button id="restore" hidden>Выбрать прерванные и ошибочные</button></section><input id="search" type="search" placeholder="Поиск по названию"><div class="tools"><button id="checkformats">Проверить качество выбранных</button><span id="probeinfo" class="count"></span></div><div class="tools"><button id="all">Выбрать видимые</button><button id="none">Снять все</button><label><input id="onlypicked" type="checkbox"> Только выбранные</label><span id="count" class="count"></span></div><div class="grid" id="grid"></div><button id="showMoreRows" class="more-rows" type="button" hidden>Показать ещё</button></main><div class="bar"><div class="inside"><button id="export">Сохранить список</button><button class="primary" id="start">Скачать выбранные</button><div class="status" id="status">Выбирайте только материалы, которые разрешено сохранять.</div></div></div><div class="confirm-backdrop" id="confirmPanel" hidden><section class="confirm-panel" role="dialog" aria-modal="true" aria-labelledby="confirmTitle"><h2 id="confirmTitle">Подтверждение загрузки</h2><p id="confirmCount"></p><p>Подтвердите, что вам разрешено сохранять выбранные материалы.</p><div class="confirm-actions"><button id="cancelDownload" type="button">Отмена</button><button id="approveDownload" type="button" class="primary">Подтвердить</button></div></section></div><script>
const rows=__DATA__,token='__TOKEN__',picked=new Set(),grid=document.getElementById('grid'),search=document.getElementById('search'),count=document.getElementById('count'),status=document.getElementById('status'),start=document.getElementById('start');
let visible=[],probeBusy=false,probePending=false;const choices=new Map(),probes=new Map(),controls=new Map();const el=(tag,cls)=>{let x=document.createElement(tag);if(cls)x.className=cls;return x};
const initialSearch=__SEARCH_STATE__, cardsPerBatch=72;
const filesFolderURL=__FILES_FOLDER__, filesFolderName=__FILES_FOLDER_NAME__;
let currentView=__VIEW__, viewRevision=__REVISION__, pollRevision=0, cardLimit=cardsPerBatch;
const siteNames=__SITES__, searchWords=__WORDS__, siteQuery=document.getElementById('siteQuery');
const submitSiteSearch=document.getElementById('submitSiteSearch'), siteSearchResult=document.getElementById('siteSearchResult');
let chosenSite='tubesafari', searchLoading=false, searchPending=false, stopPending=false, connected=!token;
let viewRun=initialSearch.run||'', presentedRun='', activeSearch=initialSearch, restoredQueue=false;
const siteButtons=new Map(), wordButtons=new Map();
const removePending=new Set();
function searchButton(text,parent,handler,cls=''){
    const button=el('button',cls);button.type='button';button.textContent=text;
    button.addEventListener('click',handler);document.getElementById(parent).append(button);return button;
}
function queryTokens(){return siteQuery.value.trim().split(/\\s+/).filter(Boolean)}
function refreshSearch(){
    const locked=searchLoading||searchPending;
    siteButtons.forEach((b,id)=>{b.setAttribute('aria-pressed',String(chosenSite===id));b.disabled=locked});
    const words=new Set(queryTokens().map(w=>w.toLowerCase()));
    wordButtons.forEach((b,w)=>{b.setAttribute('aria-pressed',String(words.has(w)));b.disabled=locked});
    siteQuery.readOnly=locked;
    submitSiteSearch.disabled=!connected||locked||!siteQuery.value.trim();
    const stopButton=document.getElementById('stopSearch');
    stopButton.hidden=!searchLoading;
    stopButton.disabled=!connected||stopPending||activeSearch.phase==='stopping';
    stopButton.textContent=activeSearch.phase==='stopping'?'Останавливаем…':'Остановить поиск';
}
function displaySearch(result){
    if(!result||result.phase==='idle')return;
    activeSearch=result;
    if(result.run&&result.run!==presentedRun){presentedRun=result.run;chosenSite=result.site;siteQuery.value=result.query;}
    searchLoading=['loading','stopping'].includes(result.phase);
    const progress=' · страниц '+(result.pages||0)+' · найдено '+(result.count||0);
    const statusLine={loading:'Поиск на '+siteNames[result.site],stopping:'Останавливаем поиск',
        ready:siteNames[result.site]+' · '+result.query,stopped:'Поиск остановлен',restored:'Результаты предыдущего запуска',error:'Ошибка поиска'}[result.phase]||'';
    siteSearchResult.textContent=statusLine+progress+(result.detail?' · '+result.detail:'')+(result.storage_error?' · '+result.storage_error:'');
    if(!searchLoading&&(result.phase==='error'||!result.count)&&result.url?.startsWith('https://')){
        const link=el('a');link.textContent='Открыть поиск на сайте';link.href=result.url;link.target='_blank';link.rel='noopener noreferrer';
        siteSearchResult.append(' ',link);
    }
    refreshSearch();
}
async function runSiteSearch(query){
    if(!connected||searchLoading||searchPending||!query.trim())return;
    siteQuery.value=query.trim();searchPending=true;refreshSearch();
    try{
        const data=await request('/search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({site:chosenSite,query:siteQuery.value})});
        pollRevision++;displaySearch(data.site_search);
    }catch(error){siteSearchResult.textContent=error.message}
    finally{searchPending=false;refreshSearch();poll()}
}
async function stopSiteSearch(){
    if(!connected||stopPending||activeSearch.phase!=='loading')return;
    stopPending=true;refreshSearch();
    try{
        const data=await request('/stop-search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({run:activeSearch.run})});
        pollRevision++;displaySearch(data.site_search);
    }catch(error){siteSearchResult.textContent=error.message}
    finally{stopPending=false;refreshSearch();poll()}
}
function applyView(data){
    if(!data.view||data.site_search.revision<=viewRevision)return;
    for(const [index,row] of data.view.rows.entries())rows[data.view.offset+index]=row;
    for(const [id,row] of Object.entries(data.view.updated||{}))rows[Number(id)]=row;
    currentView=data.view.ids;viewRevision=data.site_search.revision;
    if(data.site_search.run!==viewRun){
        viewRun=data.site_search.run;picked.clear();search.value='';cardLimit=cardsPerBatch;
        document.getElementById('onlypicked').checked=false;
    }
    document.getElementById('total').hidden=true;render();
}
function initSiteSearch(){
    let host;try{host=new URL(rows[currentView[0]].url).hostname}catch{}
    if(host&&/^(?:.+\\.)?xhamster\\.com$/.test(host))chosenSite='xhamster';
    if(host&&/^(?:www\\.)?txxx\\.(?:com|me|tube)$/.test(host))chosenSite='txxx';
    document.getElementById('siteSearch').hidden=false;
    for(const [id,name] of Object.entries(siteNames))siteButtons.set(id,searchButton(name,'sitePicks',()=>{chosenSite=id;refreshSearch()}));
    for(const word of searchWords)wordButtons.set(word,searchButton(word,'queryWords',()=>{
        const tokens=queryTokens();
        const active=tokens.some(w=>w.toLowerCase()===word);
        siteQuery.value=(active?tokens.filter(w=>w.toLowerCase()!==word):[...tokens,word]).join(' ');
        refreshSearch();
    },'query-word'));
    submitSiteSearch.onclick=()=>runSiteSearch(siteQuery.value);
    document.getElementById('stopSearch').onclick=stopSiteSearch;
    siteQuery.oninput=refreshSearch;
    siteQuery.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();runSiteSearch(siteQuery.value)}};
    displaySearch(initialSearch);refreshSearch();
}
async function removeJob(id,ticket){
    if(!connected||removePending.has(ticket))return;
    removePending.add(ticket);const node=jobNodes.get(ticket);if(node)node.remove.disabled=true;
    try{
        const data=await request('/remove',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,ticket})});
        pollRevision++;busy=data.busy;restoredQueue=data.queue_restored;drawJobs(data.jobs);
        if(data.message)status.textContent=data.message;
    }catch(error){status.textContent=error.message}
    finally{removePending.delete(ticket);if(jobNodes.has(ticket))jobNodes.get(ticket).remove.disabled=!connected;refresh();poll()}
}
const selectionKey='vd37:'+JSON.stringify(rows.map(r=>r.url));try{let stored=JSON.parse(localStorage.getItem(selectionKey)||'[]');for(let i of stored){if(Number.isInteger(i)&&i>=0&&i<rows.length)picked.add(i)}}catch(e){}
function refresh(){try{localStorage.setItem(selectionKey,JSON.stringify([...picked]))}catch(e){}count.textContent='Выбрано: '+picked.size;start.disabled=(!connected&&!!token)||!picked.size||pending||!!startSubmission;start.textContent=startSubmission?'Подтверждаем запуск…':busy?'Добавить к загрузкам':'Скачать выбранные';document.getElementById('export').disabled=!picked.size;document.getElementById('checkformats').disabled=!token||!connected||!picked.size||probeBusy||probePending;document.getElementById('probeinfo').textContent=probeBusy?'Проверка форматов…':'';for(let [i,c] of controls){c.button.disabled=!token||!connected||probeBusy||probePending;c.select.disabled=probeBusy||probePending}}
function updateControl(i){let c=controls.get(i);if(!c)return;let p=probes.get(i)||{};let val=choices.get(i)||'best';c.select.replaceChildren();let auto=el('option');auto.value='best';auto.textContent='Авто · лучшее';c.select.append(auto);for(let f of p.formats||[]){let o=el('option');o.value='id:'+f.id;o.textContent=f.label;c.select.append(o)}if(val!=='best'&&!(p.formats||[]).some(f=>'id:'+f.id===val)){let o=el('option');o.value=val;o.textContent='Выбранный формат (нужна проверка)';c.select.append(o)}c.select.value=val;let unsupported=/Unsupported URL/i.test(p.error||'');c.note.classList.toggle('unsupported',unsupported);c.note.title=unsupported?p.error:'';c.note.textContent=(unsupported?'Открытый источник не распознан. '+p.error:p.error)||({queued:'В очереди на проверку',checking:'Определяем качество…',ready:(p.formats||[]).length+' доступных форматов'+(p.source?' · '+p.source:'')+(p.source_kind?' · '+p.source_kind:'')}[p.status])||'Качество ещё не проверено';c.button.textContent=p.status==='ready'?'Обновить форматы':'Проверить качество'}
async function probe(ids){if(!token||!connected||!ids.length||probeBusy||probePending)return;probePending=true;refresh();try{let d=await request('/probe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids})});applyProbes(d)}catch(e){status.textContent='Не удалось проверить форматы: '+e.message}finally{probePending=false;refresh();poll()}}
function applyProbes(d){probeBusy=!!d.probe_busy;for(let [key,p] of Object.entries(d.probes||{})){let i=Number(key),old=probes.get(i);if(JSON.stringify(old)!==JSON.stringify(p)){probes.set(i,p);updateControl(i)}}}

function attachThumbnail(container,placeholder,url){
    placeholder.hidden=false;
    if(!url){placeholder.textContent='Нет адреса миниатюры';return}
    placeholder.textContent='Загрузка миниатюры…';
    const image=el('img');image.loading='lazy';image.referrerPolicy='no-referrer';image.alt='';
    image.onload=()=>{placeholder.hidden=true};
    image.onerror=()=>{image.remove();placeholder.hidden=false;placeholder.textContent='Миниатюра недоступна'};
    container.append(image);image.src=url;
}
function render(){grid.replaceChildren();controls.clear();let q=search.value.toLowerCase();const only=document.getElementById('onlypicked').checked;
const matched=currentView.filter(i=>(!q||rows[i].title.toLowerCase().includes(q))&&(!only||picked.has(i)));
visible=matched.slice(0,cardLimit);const more=document.getElementById('showMoreRows');more.hidden=matched.length<=cardLimit;
more.textContent='Показать ещё '+Math.min(cardsPerBatch,Math.max(0,matched.length-cardLimit));
visible.forEach(i=>{const r=rows[i];let card=el('article','tile'),pic=el('div','pic'),placeholder=el('span');placeholder.className='thumbstatus';pic.append(placeholder);attachThumbnail(pic,placeholder,r.thumb);let cb=el('input');cb.type='checkbox';cb.checked=picked.has(i);cb.onchange=()=>{cb.checked?picked.add(i):picked.delete(i);if(document.getElementById('onlypicked').checked)render();else refresh()};pic.append(cb);if(r.duration){let d=el('span','dur');d.textContent=r.duration;pic.append(d)}let title=el('div','name');title.textContent=r.title||('Видео '+(i+1));let ctl=el('div','formatctl'),select=el('select'),button=el('button'),note=el('small');select.setAttribute('aria-label','Качество видео '+(i+1));select.onchange=()=>choices.set(i,select.value);button.textContent='Проверить качество';button.onclick=()=>probe([i]);ctl.append(select,button,note);card.append(pic,title,ctl);controls.set(i,{select,button,note});updateControl(i);pic.onclick=e=>{if(e.target!==cb){cb.checked=!cb.checked;cb.onchange()}};grid.append(card)});refresh()}
function exportList(){let a=el('a'),u=URL.createObjectURL(new Blob([JSON.stringify([...picked].map(i=>({url:rows[i].url,quality:choices.get(i)||'best'})),null,2)],{type:'application/json'}));a.href=u;a.download='selected_videos.json';a.click();setTimeout(()=>URL.revokeObjectURL(u),3000);status.textContent='Список с индивидуальными форматами экспортирован.'}
document.getElementById('checkformats').onclick=()=>probe([...picked]);search.oninput=()=>{cardLimit=cardsPerBatch;render()};document.getElementById('onlypicked').onchange=()=>{cardLimit=cardsPerBatch;render()};document.getElementById('showMoreRows').onclick=()=>{cardLimit+=cardsPerBatch;render()};document.getElementById('all').onclick=()=>{visible.forEach(i=>picked.add(i));render()};document.getElementById('none').onclick=()=>{picked.clear();render()};document.getElementById('export').onclick=exportList;
const manager=document.getElementById('manager'),queue=document.getElementById('queue'),connection=document.getElementById('connection');let busy=false,pending=false,misses=0,jobNodes=new Map();
const connectionPanel=document.getElementById('connectionPanel'),connectionHelp=document.getElementById('connectionHelp'),reconnect=document.getElementById('reconnect'),reloadPanel=document.getElementById('reloadPanel');const labels={queued:'В очереди',connecting:'Анализ форматов',downloading:'Загрузка',finalizing:'Сохранение',interrupted:'Прервано',cancelling:'Отменяем…',cancelled:'Отменено',done:'Готово',error:'Ошибка'};
function mb(n){return Number.isFinite(n)?(n/1048576).toFixed(1)+' МБ':'—'}
function makeJobCard(job){
    const row=rows[job.id],card=el('article','job');
    if(row.thumb){
        const image=el('img');image.alt='';image.loading='lazy';image.referrerPolicy='no-referrer';
        image.onerror=()=>image.remove();image.src=row.thumb;card.append(image);
    }
    const title=el('div','jobtitle');title.textContent=row.title||('Видео '+(job.id+1));
    const remove=el('button','job-remove');remove.type='button';remove.textContent='×';
    remove.setAttribute('aria-label','Убрать из очереди '+title.textContent);
    remove.title='Убрать из очереди';
    remove.onclick=()=>removeJob(job.id,job.ticket);
    const line=el('div','jobline'),label=el('span'),pct=el('strong'),progress=el('progress');
    const detail=el('div','jobdetail'),formats=el('details'),head=el('summary'),fmt=el('div','jobdetail');
    line.append(label,pct);progress.max=100;head.textContent='Форматы';formats.append(head,fmt);
    const folder=el('a','job-folder'),folderHint=el('div','job-folder-hint');
    const fileActions=el('details','job-file-actions'),fileHead=el('summary'),doneFile=el('div','jobdetail');
    fileHead.textContent='Файл и сохранение';fileActions.hidden=true;
    folder.hidden=true;folderHint.hidden=true;
    folder.textContent='Сохранить копию в «Файлы»';
    folder.setAttribute('aria-label','Экспортировать завершённый локальный файл');
    folder.rel='noreferrer';
    folderHint.textContent='Папка: '+filesFolderName;
    const pathBtn=el('button','job-folder'),pathText=el('textarea','job-folder-hint');
    pathBtn.type='button';pathBtn.textContent='Путь / команда экспорта';pathBtn.hidden=true;
    pathText.readOnly=true;pathText.rows=4;pathText.style.width='100%';pathText.hidden=true;
    pathBtn.onclick=async()=>{
        pathText.hidden=false;
        try{
            const info=await request('/local-file-info?ticket='+encodeURIComponent(job.ticket));
            pathText.value=info.command;
        }catch(e){pathText.value='Проверьте связь с a-Shell и наличие файла. Папка: '+filesFolderURL;}
        pathText.focus();pathText.select();
    };
    fileActions.append(fileHead,doneFile,folder,folderHint,pathBtn,pathText);
    card.append(title,remove,line,progress,detail,fileActions,formats);queue.append(card);
    return {card,label,pct,progress,detail,fmt,formats,remove,folder,folderHint,pathBtn,pathText,fileActions,doneFile};
}
function drawJobs(jobs){
    const retry=jobs.filter(j=>['error','interrupted'].includes(j.status));
    const restore=document.getElementById('restore');
    restore.hidden=!retry.length;
    restore.onclick=()=>{
        for(const job of retry){picked.add(job.id);if(job.quality)choices.set(job.id,job.quality)}
        render();status.textContent='Прерванные и ошибочные задания выбраны.';
    };
    const keep=new Set(jobs.map(j=>j.ticket));
    for(const [ticket,node] of jobNodes){
        if(!keep.has(ticket)){node.card.remove();jobNodes.delete(ticket)}
    }
    manager.hidden=!jobs.length&&connected;
    for(const j of jobs){
        let n=jobNodes.get(j.ticket);
        if(!n){n=makeJobCard(j);jobNodes.set(j.ticket,n)}
        n.remove.disabled=!connected||removePending.has(j.ticket);
        const showFolder=j.status==='done'&&!!j.file&&!!j.export_key;
        const isDone=j.status==='done'&&!!j.file;
        n.fileActions.hidden=!isDone;n.doneFile.textContent=isDone?j.file:'';
        n.detail.hidden=isDone;
        n.folder.hidden=!showFolder;n.folderHint.hidden=!showFolder;n.pathBtn.hidden=!showFolder;
        if(showFolder){n.folder.href='/local-file?ticket='+encodeURIComponent(j.ticket)+'&key='+encodeURIComponent(j.export_key);n.folder.setAttribute('download',j.file)}
        else{n.folder.removeAttribute('href');n.pathText.hidden=true}
        n.folderHint.textContent='Папка: '+filesFolderName+' · '+(showFolder?'Путь / команда — резервный вариант.':'');
        n.label.textContent=j.skipped&&j.status==='done'?'Уже скачано':labels[j.status]||j.status;n.pct.textContent=Number.isFinite(j.percent)?(j.estimated&&j.status==='downloading'?'≈':'')+Math.floor(j.percent)+'%':'—';if(['error','interrupted'].includes(j.status)){n.progress.value=Number.isFinite(j.percent)?j.percent:0;n.progress.style.accentColor='#f87171'}else{n.progress.style.accentColor='';if(Number.isFinite(j.percent)){n.progress.value=j.percent}else n.progress.removeAttribute('value');}n.formats.hidden=!j.available&&!j.format;n.fmt.textContent=(j.source?'Источник: '+j.source+'\\n':'')+(j.format?'Выбран: '+j.format+'\\n':'')+(j.available?'Доступны: '+j.available:'');n.detail.className='jobdetail'+(j.status==='error'?' error':'');n.detail.textContent=['error','interrupted'].includes(j.status)?(j.error||'Неизвестная ошибка'):j.status==='downloading'?mb(j.downloaded)+' / '+mb(j.total)+(j.speed?' · '+mb(j.speed)+'/с':'')+(Number.isFinite(j.eta)?' · '+Math.round(j.eta)+' с':''):j.status==='done'?(j.file||'Готово'):j.warning||'';if(j.status==='error'&&j.source_url){let url;try{url=new URL(j.source_url)}catch{}if(url?.protocol==='https:'){let link=el('a');link.href=url.href;link.rel='noopener noreferrer';link.target='_blank';link.textContent='Открыть источник';link.style.color='#93c5fd';n.detail.append(document.createElement('br'),link)}}
    }
    const done=jobs.filter(j=>j.status==='done').length;
    const errors=jobs.filter(j=>j.status==='error').length;
    document.getElementById('summary').textContent=(restoredQueue?'Предыдущая очередь':'Загрузки')+' · '+done+'/'+jobs.length+' · ошибок '+errors;
}
document.getElementById('prev').onclick=()=>queue.scrollBy({left:-164,behavior:'smooth'});document.getElementById('next').onclick=()=>queue.scrollBy({left:164,behavior:'smooth'});
async function request(path,options={},timeout=10000){
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);
    try{
        const response=await fetch(path,{...options,cache:'no-store',signal:controller.signal,headers:{'X-Local-Token':token,...options.headers}});
        if(!response.ok){const error=Error(await response.text());error.httpStatus=response.status;throw error}
        try{return await response.json()}catch(error){if(controller.signal.aborted)throw error;const e=Error('Некорректный JSON ответа');e.kind='response';throw e}
    }catch(error){
        if(controller.signal.aborted){const e=Error('Сервер не ответил вовремя');e.kind='timeout';throw e}
        throw error;
    }finally{clearTimeout(timer)}
}
const submissionPrefix='vd46-submission-';
let startSubmission=token?loadSubmission():null, retryAfter=0, receiptNoticeUntil=0;
function loadSubmission(){
    try{
        const entries=Object.keys(localStorage).filter(key=>key.startsWith(submissionPrefix));
        const values=entries.map(key=>{try{return JSON.parse(localStorage.getItem(key))}catch{return null}});
        return values.filter(item=>item&&/^[0-9a-f]{32}$/.test(item.submission_id)
            && Array.isArray(item.urls)&&item.urls.length&&Array.isArray(item.qualities)
            && item.urls.length===item.qualities.length).sort((a,b)=>a.created-b.created)[0]||null;
    }catch{return null}
}
function setSubmission(item){
    startSubmission=item;
    if(item)try{localStorage.setItem(submissionPrefix+item.submission_id,JSON.stringify(item))}catch{}
}
function clearSubmission(id){
    if(startSubmission?.submission_id===id)startSubmission=null;
    try{localStorage.removeItem(submissionPrefix+id)}catch{}
}
function acceptSubmission(receipt){
    if(!receipt||receipt.id!==startSubmission?.submission_id)return;
    const urls=new Set(startSubmission.urls);
    for(const id of picked)if(urls.has(rows[id].url))picked.delete(id);
    clearSubmission(receipt.id);
    receiptNoticeUntil=Date.now()+3500;
    status.textContent=receipt.added?'Принято сервером: '+receipt.added+(receipt.existing?' · уже в очереди: '+receipt.existing:''):'Выбранные ролики уже в очереди.';
    render();
}
async function sendSubmission(){
    if(!connected||pending||!startSubmission||Date.now()<retryAfter)return;
    const item=startSubmission;
    pending=true;refresh();status.textContent='Отправляем задание в a-Shell…';
    try{
        const data=await request('/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(item)},15000);
        pollRevision++;acceptSubmission(data.submission);
    }catch(error){
        if(startSubmission?.submission_id===item.submission_id){
            if(error.httpStatus&&error.httpStatus<500&&error.httpStatus!==401&&error.httpStatus!==408){
                clearSubmission(item.submission_id);
                receiptNoticeUntil=Date.now()+3500;status.textContent=error.message;
            }else{
                retryAfter=Date.now()+3000;
                status.textContent='Сервер пока не подтвердил запуск. Ждём связи с a-Shell.';
            }
        }
    }finally{pending=false;refresh();poll()}
}
let polling=false,pollAgain=false,pollTimer=null,staleSession=false,lastOK=0;
function connectionState(message,help='',stale=false){
    connectionPanel.hidden=!message;
    connection.textContent=message;
    connectionHelp.textContent=help;
    reloadPanel.hidden=!stale;
    if(message)manager.hidden=false;
}
function markOffline(message,help,stale=false){
    connected=false;staleSession=stale;
    connectionState(message,help,stale);
    for(const node of jobNodes.values())node.remove.disabled=true;
    refreshSearch();refresh();
}
function schedulePoll(delay){
    clearTimeout(pollTimer);
    if(!document.hidden&&!staleSession)pollTimer=setTimeout(poll,delay);
}
async function poll(){
    if(!token||document.hidden||staleSession)return;
    clearTimeout(pollTimer);
    if(polling){pollAgain=true;return}
    polling=true;reconnect.disabled=true;
    const revision=++pollRevision;
    try{
        if(!startSubmission)startSubmission=loadSubmission();
        const submission=startSubmission?'&submission='+startSubmission.submission_id:'';
        let data;
        try{
            data=await request('/status?view='+viewRevision+'&rows='+rows.length+submission);
        }catch(error){
            if(revision!==pollRevision){pollAgain=true;return}
            misses++;
            if(error.httpStatus===401){
                markOffline('Сессия устарела: сервер был перезапущен.','Обновите сессию. Задания, сохранённые сервером, будут восстановлены.',true);return;
            }
            if(error.httpStatus){markOffline('Сервер ответил HTTP '+error.httpStatus+'.','Проверьте сообщения a-Shell и повторите проверку связи.');return}
            if(error.kind==='response'){markOffline('Сервер доступен, но прислал некорректный ответ.','Проверьте версию запущенного скрипта.');return}
            let healthy=false;
            try{const health=await request('/health',{},3000);healthy=health.service==='video-catalog'&&health.version===54}catch{}
            if(revision!==pollRevision){pollAgain=true;return}
            const previous=lastOK?' Последняя связь: '+new Date(lastOK).toLocaleTimeString()+'.':'';
            markOffline(healthy?'Сервер доступен, но статус очереди не получен.':'Нет ответа от a-Shell.'+previous,
                healthy?'Повторяем запрос статуса.':'Вернитесь в a-Shell. Если сервер остановлен, запустите V53 с --internal. Ожидаем восстановления связи.');
            return;
        }
        if(revision!==pollRevision){pollAgain=true;return}
        if(!data||!Array.isArray(data.jobs)||!data.site_search){markOffline('Сервер прислал неизвестный формат статуса.','Проверьте версию скрипта.');misses++;return}
        connected=true;misses=0;lastOK=Date.now();
        try{
            restoredQueue=data.queue_restored;applyView(data);displaySearch(data.site_search);
            busy=data.busy;applyProbes(data);drawJobs(data.jobs);
            acceptSubmission(data.submission);
            connectionState('');refreshSearch();refresh();
            if(data.message&&!pending&&!startSubmission&&Date.now()>=receiptNoticeUntil)status.textContent=data.message;
            if(startSubmission&&!pending)sendSubmission();
        }catch(error){
            misses++;markOffline('Связь есть, но не удалось обновить интерфейс.','Ошибка отображения: '+String(error.message||error).slice(0,200));
        }
    }finally{
        polling=false;reconnect.disabled=false;
        const again=pollAgain;pollAgain=false;
        schedulePoll(again?0:connected?1200:Math.min(15000,1000*Math.pow(2,Math.min(misses,4))));
    }
}
reconnect.onclick=()=>{if(staleSession){location.reload();return}misses=0;poll()};
const confirmPanel=document.getElementById('confirmPanel'),approveDownload=document.getElementById('approveDownload'),cancelDownload=document.getElementById('cancelDownload');
let confirmedSelection=null;
function closeConfirm(){confirmPanel.hidden=true;confirmedSelection=null;start.focus()}
start.onclick=()=>{
    if(pending||startSubmission||(!connected&&!!token)||!picked.size)return;
    confirmedSelection={urls:[...picked].map(id=>rows[id].url),qualities:[...picked].map(id=>choices.get(id)||'best')};
    document.getElementById('confirmCount').textContent='Выбрано файлов: '+confirmedSelection.urls.length;
    confirmPanel.hidden=false;approveDownload.focus();
};
cancelDownload.onclick=closeConfirm;
confirmPanel.onclick=e=>{if(e.target===confirmPanel)closeConfirm()};
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!confirmPanel.hidden)closeConfirm()});
approveDownload.onclick=()=>{
    const selection=confirmedSelection;closeConfirm();
    if(!selection||pending||startSubmission||(!connected&&!!token))return;
    if(!token){exportList();status.textContent='Это автономный каталог. Запустите --batch selected_videos.json в терминале.';return}
    const submissionId=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
    setSubmission({...selection,submission_id:submissionId,created:Date.now()});retryAfter=0;sendSubmission();
};
document.addEventListener('visibilitychange',()=>{if(document.hidden)clearTimeout(pollTimer);else if(token)poll()});
window.addEventListener('pageshow',()=>{if(token)poll()});
window.addEventListener('online',()=>{if(token)poll()});
if(token){initSiteSearch();connectionState('Проверяем соединение с a-Shell…');poll();}else{status.textContent='Автономный режим: загрузка через терминал; используйте «Сохранить список».'}
document.getElementById('total').hidden=viewRevision>0;document.getElementById('total').textContent='Найдено: '+currentView.length+' · локальный каталог';render();</script></body></html>'''


def setup_lifecycle_log():
    root=Path.home()/'Documents'/'.video_downloader'
    root.mkdir(parents=True,exist_ok=True)
    logger=logging.getLogger('local_server_lifecycle')
    logger.setLevel(logging.INFO); logger.propagate=False
    if not logger.handlers:
        h=RotatingFileHandler(root/'server-lifecycle.log',maxBytes=256*1024,backupCount=2,encoding='utf-8')
        h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(h)
    return logger


class LifecycleHTTPServer(ThreadingHTTPServer):
    def __init__(self,address,handler,logger):
        self.lifecycle_log=logger
        self.last_heartbeat=time.monotonic()
        super().__init__(address,handler)
    def service_actions(self):
        now=time.monotonic()
        if now-self.last_heartbeat>=15:
            self.last_heartbeat=now
            self.lifecycle_log.info('HTTP heartbeat; threads=%s',threading.active_count())
    def handle_error(self,request,client_address):
        self.lifecycle_log.warning('HTTP handler error: %s',type(sys.exc_info()[1]).__name__)


def serve(rows,warnings,out,port,internal=False,*,safari=False,search_browser=False,search_max_pages=3):
    token=secrets.token_hex(24); export_secret=secrets.token_bytes(32); lock=threading.Lock()
    def export_key(ticket):
        return hmac.new(export_secret,ticket.encode('utf-8'),hashlib.sha256).hexdigest()
    rows=list(rows); visible_ids=list(range(len(rows))); row_ids={row['url']:i for i,row in enumerate(rows)}
    running={}; job_index={}; job_sources={}; row_versions={}; search_stop=None; receipts={}
    state={'message':'','busy':False,'jobs':[],'probe_busy':False,'probes':{},'queue_id':secrets.token_hex(8),
           'queue_restored':False,'site_search':{'phase':'idle','revision':0}}
    resolved_sources={}
    fingerprint=hashlib.sha256(json.dumps([str(out),[r['url'] for r in rows]],ensure_ascii=False).encode()).hexdigest()
    statefile=Path.home()/'Documents'/'.video_downloader'/('queue-'+fingerprint+'.json')
    searchfile=statefile.with_name('search-'+fingerprint+'.json')
    last_saved=[0.]; last_search_save=0.
    def register(row):
        if row['url'] not in row_ids:
            row_ids[row['url']]=len(rows)
            rows.append(dict(row))
        index=row_ids[row['url']]
        previous=rows[index]
        for field in ('title','thumb','duration'):
            if row.get(field) and (not previous[field] or (field=='thumb' and previous[field]!=row[field])):
                previous[field]=row[field]
                row_versions[index]=state['site_search']['revision']+1
        return index
    def valid_row(row):
        return (isinstance(row,dict) and https(row.get('url'))
                and all(isinstance(row.get(k),str) for k in ('title','thumb','duration')))
    def save_search(force=False):
        nonlocal last_search_save
        now=time.monotonic()
        if not force and now-last_search_save<2: return
        try:
            atomic_json(searchfile,{'search':state['site_search'],'rows':[rows[i] for i in visible_ids]})
            last_search_save=now
        except (OSError,ValueError) as exc:
            state['site_search']['storage_error']='Чекпойнт поиска не сохранён. '+str(exc)[:120]
    def save(force=False):
        now=time.monotonic()
        if not force and now-last_saved[0]<2: return
        try:
            catalog={j['id']:rows[j['id']] for j in state['jobs']}
            atomic_json(statefile,{'jobs':state['jobs'],'message':state['message'],'rows':catalog,'receipts':receipts}); last_saved[0]=now
        except (OSError,ValueError) as e:
            state['message']='Не удалось сохранить очередь: '+str(e)[:200]
    if statefile.is_file():
        try:
            saved=json.loads(statefile.read_text(encoding='utf-8')); jobs=saved['jobs']
            catalog=saved.get('rows',{})
            if not isinstance(jobs,list) or not isinstance(catalog,dict): raise ValueError('invalid queue')
            for j in jobs:
                if not isinstance(j,dict) or type(j.get('id')) is not int or j['id']<0: raise ValueError('invalid job id')
                row=catalog.get(str(j['id']))
                if row is not None:
                    if not valid_row(row): raise ValueError('invalid saved row')
                    j['id']=register(row)
                elif j['id']>=len(visible_ids): raise ValueError('invalid job id')
                if j.get('status') not in JOB_TERMINAL:
                    tries=j.get('resumes',0)
                    # Только задания, созданные V54, в режиме «Авто»; не более трёх раз.
                    if j.get('auto') is True and j.get('status')!='cancelling' and j.get('quality')=='best' and type(tries) is int and 0<=tries<3:
                        j.update(status='queued',error='',resumes=tries+1)
                    else: j.update(status='interrupted',error='Прервано. Проверьте формат и запустите повторно.')
                j['ticket']=secrets.token_hex(8)
            if len({j['id'] for j in jobs})!=len(jobs): raise ValueError('invalid queue')
            job_index.update((j['id'],j) for j in jobs)
            state.update(jobs=jobs,queue_restored=bool(jobs),message='Восстановлена очередь предыдущего запуска.')
            previous_receipts=saved.get('receipts',{})
            if isinstance(previous_receipts,dict):
                receipts.update((key,value) for key,value in list(previous_receipts.items())[-1024:]
                                if SUBMISSION_ID.fullmatch(key) and isinstance(value,dict)
                                and isinstance(value.get('signature'),str)
                                and type(value.get('added')) is int and type(value.get('existing')) is int)
        except (OSError,ValueError,KeyError,TypeError): state['message']='Сохранённая очередь не прочитана.'
    if searchfile.is_file():
        try:
            saved=json.loads(searchfile.read_text(encoding='utf-8'))
            result=saved['search']; catalog=saved['rows']
            if not isinstance(result,dict) or result.get('site') not in SEARCH_SITES or not isinstance(catalog,list): raise ValueError('invalid saved search')
            if any(not valid_row(row) for row in catalog): raise ValueError('invalid saved row')
            visible_ids[:]=list(dict.fromkeys(register(row) for row in catalog))
            state['site_search']={'site':result['site'],'query':str(result.get('query',''))[:150],
                'url':result.get('url') if https(result.get('url')) else '',
                'phase':'restored','revision':1,'run':secrets.token_hex(8),'count':len(visible_ids),
                'pages':result.get('pages',0) if isinstance(result.get('pages',0),int) else 0,
                'detail':'Поиск был прерван.' if result.get('phase') in ('loading','stopping') else ''}
        except (OSError,ValueError,KeyError,TypeError): warnings=[*warnings,'Не удалось восстановить результаты прошлого поиска.']
    def update(job,values):
        with lock:
            if job_index.get(job['id']) is not job: return
            status=values.get('status')
            if job['status'] in ('cancelling','cancelled') and status!='cancelled':
                if status=='done': job.update(status='cancelled',error=''); save(True)
                return
            job.update(values); save(status in JOB_TERMINAL)
    def queue_status():
        waiting=sum(job['status']=='queued' for job in state['jobs'])
        state['busy']=bool(running or waiting)
        if state['busy']:
            stopping=sum(event.is_set() for event in running.values())
            message=f'Активных загрузок: {len(running)-stopping}. В очереди: {waiting}.'
            state['message']=f'{message} Останавливается: {stopping}.' if stopping else message
        elif state['jobs']:
            jobs=state['jobs']
            state['message']=(f'Готово: {sum(j["status"]=="done" for j in jobs)} из {len(jobs)}. '
                              f'Ошибок: {sum(j["status"]=="error" for j in jobs)}. Папка: {out}')
        else:
            state['message']='Очередь пуста.'
    def worker(job,url,source,event):
        try:
            download([url],out,lambda msg:print(msg,flush=True),lambda _,values:update(job,values),
                     job['quality'],{url:source} if source else {},lambda _:event.is_set())
        except Exception as e:
            update(job,{'status':'cancelled' if event.is_set() else 'error','error':str(e)[:1000]})
        finally:
            with lock:
                running.pop(job['id'],None)
                schedule_locked()
                save(True)
    def schedule_locked():
        while len(running)<DOWNLOAD_SLOTS:
            job=next((j for j in state['jobs'] if j['status']=='queued' and j['id'] not in running),None)
            if job is None: break
            event=threading.Event()
            running[job['id']]=event
            source=job_sources.pop(job['ticket'],None)
            job['status']='connecting'
            try: threading.Thread(target=worker,args=(job,rows[job['id']]['url'],source,event),daemon=True).start()
            except RuntimeError as exc:
                running.pop(job['id'],None)
                job.update(status='error',error=str(exc))
        queue_status()
    def publish_search(found,address,pages,run):
        with lock:
            result=state['site_search']
            if result.get('run')!=run or result['phase']=='stopping': return
            visible_ids[:]=list(dict.fromkeys(register(row) for row in found))
            result.update(revision=result['revision']+1,count=len(visible_ids),url=address,pages=pages)
            save_search(force=pages==1)
    def search_worker(site,query,run,stop):
        try:
            found,address,notes=search_catalog(site,query,browser=search_browser,max_pages=search_max_pages,
                on_page=lambda data,url,pages:publish_search(data,url,pages,run),stop=stop)
            with lock:
                result=state['site_search']
                if result.get('run')!=run: return
                if stop.is_set(): result.update(phase='stopped',detail='')
                else:
                    ids=list(dict.fromkeys(register(row) for row in found))
                    if ids!=visible_ids or any(row_versions.get(i,0)>result['revision'] for i in ids):
                        visible_ids[:]=ids
                        result['revision']+=1
                    result.update(phase='ready',count=len(visible_ids),url=address,detail=' '.join(notes)[:500])
                save_search(True)
        except Exception as exc:
            with lock:
                result=state['site_search']
                if result.get('run')==run:
                    result.update(phase='stopped' if stop.is_set() else 'error',detail='' if stop.is_set() else str(exc)[:500])
                    save_search(True)
    def probe_worker(ids):
        try:
            for i in ids:
                with lock: state['probes'][i]={'status':'checking'}
                try:
                    with lock: resolved_sources.pop(i,None)
                    resolved=resolve_source(rows[i]['url'])
                    formats=probe_formats(rows[i]['url'],resolved)
                    with lock: resolved_sources[i]=resolved[0]
                    result={'status':'ready','formats':formats,'source':urlsplit(resolved[0]).hostname,'source_kind':resolved[2]}
                except Exception as e:
                    result={'status':'error','error':str(e)[:800],'source_url':e.source_url if isinstance(e,SourceError) else None}
                with lock: state['probes'][i]=result
        finally:
            with lock: state['probe_busy']=False
    class Handler(BaseHTTPRequestHandler):
        timeout=15
        def reply(self,code,body,kind='text/plain; charset=utf-8'):
            b=body.encode('utf-8')
            try:
                self.send_response(code)
                self.send_header('Content-Type',kind)
                self.send_header('Content-Length',str(len(b)))
                self.send_header('Cache-Control','no-store')
                self.send_header('Referrer-Policy','no-referrer')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src https:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(b)
            except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):
                self.close_connection=True
        def submission_reply(self,submission_id,receipt):
            data={'id':submission_id,'added':receipt['added'],'existing':receipt['existing']}
            return self.reply(200,json.dumps({'submission':data}), 'application/json')
        def valid(self): return self.headers.get('Host') in (f'127.0.0.1:{port}',f'localhost:{port}')
        def auth(self): return self.valid() and secrets.compare_digest(self.headers.get('X-Local-Token',''),token)
        def json_reply(self):
            revision=parse_qs(urlsplit(self.path).query)
            with lock:
                data=dict(state)
                data['jobs']=[dict(j,export_key=export_key(j['ticket'])) if j.get('status')=='done' and j.get('file') else dict(j) for j in state['jobs']]
                submission_id=revision.get('submission',[''])[0]
                record=receipts.get(submission_id)
                if record: data['submission']={'id':submission_id,'added':record['added'],'existing':record['existing']}
                if 'view' in revision and revision['view']!=[str(state['site_search']['revision'])]:
                    raw=revision.get('rows',['0'])[0]
                    start=min(int(raw),len(rows)) if raw.isascii() and raw.isdigit() and len(raw)<8 else 0
                    version=revision['view'][0]
                    seen=int(version) if version.isascii() and version.isdigit() and len(version)<9 else 0
                    data['view']={'ids':visible_ids,'rows':rows[start:],'offset':start,
                                  'updated':{i:rows[i] for i in visible_ids if i<start and row_versions.get(i,0)>seen}}
                body=json.dumps(data,ensure_ascii=False)
            return self.reply(200,body,'application/json')
        def do_GET(self):
            if not self.valid(): return self.reply(403,'Forbidden')
            path=urlsplit(self.path).path
            if path=='/':
                with lock: page=render(rows,warnings,token,visible_ids,state['site_search']['revision'],state['site_search'],out=out)
                return self.reply(200,page,'text/html; charset=utf-8')
            if path=='/health':
                return self.reply(200,json.dumps({'service':'video-catalog','version':54}), 'application/json')
            if path in ('/local-file','/local-file-info'):
                params=parse_qs(urlsplit(self.path).query)
                if path=='/local-file-info':
                    if not self.auth(): return self.reply(401,'Сессия панели устарела.')
                ticket=params.get('ticket',[''])[0]
                if path=='/local-file' and not secrets.compare_digest(params.get('key',[''])[0],export_key(ticket)):
                    return self.reply(403,'Forbidden')
                with lock:
                    job=next((j for j in state['jobs'] if j['ticket']==ticket and j.get('status')=='done'),None)
                    name=job.get('file') if job else None
                    expected=job.get('filesize') if job else None
                if not name: return self.reply(404,'Завершённый файл не найден')
                try: file,size=local_file(out,name,expected)
                except (OSError,ValueError): return self.reply(404,'Файл отсутствует или изменён. Проверьте папку сохранения.')
                if path=='/local-file-info':
                    return self.reply(200,json.dumps({'path':str(file),'size':size,'command':'open '+shlex.quote(str(file))},ensure_ascii=False),'application/json')
                try:
                    with file.open('rb') as src:
                        info=os.fstat(src.fileno())
                        if info.st_size!=size: return self.reply(409,'Файл изменился')
                        etag=f'"{size:x}-{info.st_mtime_ns:x}"'
                        span=byte_range(self.headers.get('Range'),size) if self.headers.get('If-Range') in (None,etag) else None
                        if span==():
                            self.send_response(416); self.send_header('Content-Range',f'bytes */{size}')
                            self.send_header('Content-Length','0'); self.end_headers(); return
                        start,end=span or (0,size-1); left=end-start+1
                        # 15 с хватает для запросов панели, но не для паузы iPhone во время скачивания.
                        self.connection.settimeout(900)
                        self.send_response(206 if span else 200)
                        if span: self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
                        self.send_header('Accept-Ranges','bytes'); self.send_header('ETag',etag)
                        self.send_header('Content-Type',mimetypes.guess_type(file.name)[0] or 'application/octet-stream')
                        self.send_header('Content-Disposition',"attachment; filename*=UTF-8''"+quote(file.name,safe=''))
                        self.send_header('Content-Length',str(left))
                        self.send_header('Cache-Control','no-store')
                        self.send_header('Referrer-Policy','no-referrer')
                        self.send_header('X-Content-Type-Options','nosniff')
                        self.end_headers(); src.seek(start)
                        while left:
                            chunk=src.read(min(256*1024,left))
                            if not chunk: raise OSError('Файл укоротился во время отдачи')
                            self.wfile.write(chunk); left-=len(chunk)
                except OSError: self.close_connection=True
                return
            if path=='/status':
                if self.auth(): return self.json_reply()
                return self.reply(401,'Сессия панели устарела. Обновите страницу.')
            self.reply(404,'Not found')
        def do_POST(self):
            if self.path not in ('/start','/probe','/search','/stop-search','/cancel','/remove') or not self.valid() or self.headers.get('Content-Type','').split(';')[0]!='application/json' or self.headers.get('Origin') not in (None,f'http://127.0.0.1:{port}',f'http://localhost:{port}'): return self.reply(403,'Forbidden')
            if not self.auth():
                if self.headers.get('X-Local-Token'): return self.reply(401,'Сессия панели устарела. Обновите страницу.')
                return self.reply(403,'Forbidden')
            try:
                n=int(self.headers.get('Content-Length','0'))
                if not 0<n<1000000: raise ValueError()
                payload=json.loads(self.rfile.read(n))
                if not isinstance(payload,dict): raise ValueError()
            except Exception: return self.reply(400,'Некорректный запрос')
            if self.path=='/search': return self.start_search(payload)
            if self.path=='/stop-search': return self.stop_search(payload)
            if self.path=='/cancel': return self.cancel_job(payload)
            if self.path=='/remove': return self.remove_job(payload)
            try:
                submission_id=payload.get('submission_id') if self.path=='/start' else None
                if submission_id is not None:
                    if not isinstance(submission_id,str) or not SUBMISSION_ID.fullmatch(submission_id): raise ValueError()
                    urls=payload['urls']
                    if not isinstance(urls,list) or not urls or not all(https(u) for u in urls) or len(set(urls))!=len(urls): raise ValueError()
                    ids=None; size=len(urls)
                else:
                    urls=None; ids=payload['ids']
                    if not isinstance(ids,list) or not ids or not all(type(i) is int and 0<=i<len(rows) for i in ids) or len(set(ids))!=len(ids): raise ValueError()
                    size=len(ids)
                qualities=payload.get('qualities',['best']*size)
                if not isinstance(qualities,list) or len(qualities)!=size or not all(isinstance(q,str) and (q=='best' or q.startswith('id:')) and len(q)<=500 for q in qualities): raise ValueError()
            except Exception: return self.reply(400,'Некорректный выбор')
            if self.path=='/probe': return self.start_probe(ids)
            return self.enqueue(ids,qualities,submission_id,urls)
        def start_probe(self,ids):
            with lock:
                if state['probe_busy']: return self.reply(409,'Проверка форматов уже выполняется')
                state['probe_busy']=True
                for i in ids: state['probes'][i]={'status':'queued'}
            try: threading.Thread(target=probe_worker,args=(ids,),daemon=True).start()
            except RuntimeError as exc:
                with lock:
                    state['probe_busy']=False
                    for i in ids: state['probes'][i]={'status':'error','error':str(exc)}
            return self.json_reply()
        def enqueue(self,ids,qualities,submission_id=None,urls=None):
            with lock:
                if submission_id:
                    signature=hashlib.sha256(json.dumps([urls,qualities],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
                    receipt=receipts.get(submission_id)
                    if receipt:
                        if signature!=receipt['signature']: return self.reply(409,'Номер запроса уже использован для другого списка')
                        return self.submission_reply(submission_id,receipt)
                    if any(url not in row_ids for url in urls):
                        return self.reply(409,'Выдача изменилась. Выберите ролики заново.')
                    ids=[row_ids[url] for url in urls]
                items=[]
                for i,quality in zip(ids,qualities):
                    previous=job_index.get(i)
                    if previous and previous['status'] not in JOB_TERMINAL: continue
                    source=resolved_sources.get(i)
                    if quality!='best' and (not source or not any('id:'+f['id']==quality for f in state['probes'].get(i,{}).get('formats',[]))):
                        return self.reply(400,'Формат изменился: обновите список и выберите снова')
                    items.append((i,quality,previous,source))
                for i,quality,previous,source in items:
                    if previous: state['jobs'].remove(previous)
                    job={'id':i,'ticket':secrets.token_hex(8),'status':'queued','percent':0,'quality':quality,'auto':True}
                    job_index[i]=job
                    state['jobs'].append(job)
                    if source: job_sources[job['ticket']]=source
                if submission_id:
                    receipt={'signature':signature,'added':len(items),'existing':len(ids)-len(items)}
                    receipts[submission_id]=receipt
                    while len(receipts)>1024: del receipts[next(iter(receipts))]
                if items:
                    state['queue_restored']=False
                    save(True)
                    schedule_locked()
                else:
                    state['message']='Выбранные ролики уже в очереди.'
                    if submission_id: save(True)
            if submission_id: return self.submission_reply(submission_id,receipt)
            return self.json_reply()
        def start_search(self,payload):
            nonlocal search_stop
            site=payload.get('site'); query=payload.get('query')
            if not isinstance(site,str) or site not in SEARCH_SITES or not isinstance(query,str):
                return self.reply(400,'Укажите сайт и поисковый запрос')
            query=' '.join(query.split())
            if len(query)>150 or not query.isprintable() or not any(c.isalnum() for c in query):
                return self.reply(400,'Введите от 1 до 150 символов')
            with lock:
                result=state['site_search']
                if result['phase'] in ('loading','stopping'): return self.reply(409,'Поиск уже выполняется')
                run=secrets.token_hex(8); stop=search_stop=threading.Event()
                visible_ids.clear()
                state['site_search']={'phase':'loading','run':run,'revision':result['revision']+1,
                    'site':site,'query':query,'url':site_search_url(site,query),'detail':'','count':0,'pages':0}
                save_search(True)
            try: threading.Thread(target=search_worker,args=(site,query,run,stop),daemon=True).start()
            except RuntimeError as exc:
                with lock: state['site_search'].update(phase='error',detail=str(exc))
            return self.json_reply()
        def stop_search(self,payload):
            with lock:
                result=state['site_search']
                if result.get('run')!=payload.get('run') or result['phase']!='loading' or search_stop is None:
                    return self.reply(409,'Этот поиск уже завершён')
                search_stop.set()
                result['phase']='stopping'
                save_search(True)
            return self.json_reply()
        def cancel_job(self,payload):
            job_id=payload.get('id')
            with lock:
                job=job_index.get(job_id) if type(job_id) is int and payload.get('queue_id')==state['queue_id'] else None
                if not job or job['status'] not in JOB_CANCELLABLE:
                    return self.reply(409,'Эту загрузку уже нельзя отменить')
                event=running.get(job_id) if job['status']!='queued' else None
                if event: event.set()
                job_sources.pop(job['ticket'],None)
                job.update(status='cancelling' if event else 'cancelled',error='')
                schedule_locked()
                save(True)
            return self.json_reply()
        def remove_job(self,payload):
            job_id=payload.get('id')
            with lock:
                job=job_index.get(job_id) if type(job_id) is int else None
                if not job or payload.get('ticket')!=job['ticket']:
                    return self.reply(409,'Эта карточка уже убрана или обновилась')
                event=running.get(job_id) if job['status'] not in JOB_TERMINAL and job['status']!='queued' else None
                if event: event.set()
                job_sources.pop(job['ticket'],None)
                state['jobs'].remove(job)
                del job_index[job_id]
                schedule_locked()
                save(True)
            return self.json_reply()
        def log_message(self,*args): pass
    lifecycle=setup_lifecycle_log()
    lifecycle.info('START port=%s internal=%s safari=%s',port,internal,safari)
    try:
        local_server=LifecycleHTTPServer(('127.0.0.1',port),Handler,lifecycle)
    except OSError as exc:
        lifecycle.error('BIND FAILED: %s',type(exc).__name__)
        print(f'Не удалось запустить локальный сервер на 127.0.0.1:{port}: {exc}. Проверьте, не запущена ли другая версия. Остановите её Ctrl+C или задайте другой --port.',flush=True)
        return 1
    reason='unknown'
    server_errors=[]
    with local_server as server:
        lifecycle.info('LISTENING')
        with lock:
            if any(j['status']=='queued' for j in state['jobs']):
                schedule_locked(); save(True)
        print(f'Сервер готов: http://127.0.0.1:{port}/. Для остановки Ctrl+C.',flush=True)
        def server_loop():
            try:
                server.serve_forever()
            except BaseException as exc:
                server_errors.append(type(exc).__name__)
                lifecycle.error('SERVER LOOP FAILED: %s',type(exc).__name__)
                raise
            finally:
                lifecycle.info('SERVER LOOP EXIT')
        if internal or safari:
            t=threading.Thread(target=server_loop,daemon=True);t.start()
            address=f'http://127.0.0.1:{port}/'
            name='Safari' if safari else 'встроенный браузер a-Shell'
            try:
                lifecycle.info('BROWSER OPEN requested')
                os.environ['BROWSER']='safari' if safari else 'internalbrowser'
                import webbrowser
                try:
                    opened=webbrowser.open(address)
                except Exception as exc:
                    lifecycle.warning('BROWSER OPEN failed: %s',type(exc).__name__)
                    opened=False
                lifecycle.info('BROWSER OPEN returned: %s',bool(opened))
                if not opened:
                    print(f'Не удалось открыть {name} автоматически. Откройте {address} вручную.',flush=True)
                while t.is_alive(): t.join(0.5)
                reason='server thread exited: '+(server_errors[0] if server_errors else 'normal return')
            except KeyboardInterrupt:
                reason='KeyboardInterrupt'
                lifecycle.warning('INTERRUPT received in main thread')
            except Exception as exc:
                reason='main exception: '+type(exc).__name__
                lifecycle.error('MAIN FAILED: %s',type(exc).__name__)
                print(f'{name}: {exc}',flush=True)
            finally:
                if t.is_alive(): server.shutdown();t.join()
        else:
            try:
                server_loop();reason='server loop returned'
            except KeyboardInterrupt:
                reason='KeyboardInterrupt'
                lifecycle.warning('INTERRUPT received in main thread')
            except Exception as exc:
                reason='server exception: '+type(exc).__name__
    with lock:
        if state['jobs']: save(True)
        if state['site_search']['phase']!='idle': save_search(True)
    lifecycle.info('STOP reason=%s',reason)
    print('Сервер остановлен: '+reason,flush=True)
    return 0 if reason=='KeyboardInterrupt' else 1


def page_report(url,fetch=None):
    """Одна короткая строка о структуре страницы плеера (только имена, без значений)."""
    fetch=fetch or (lambda u: read_page(u,follow_external=True))
    try:
        with public_dns_only(): source,base=fetch(url)
    except Exception as exc:
        return f'Страница плеера не прочитана ({type(exc).__name__}: {str(exc)[:100]})'
    low=source.lower()
    marks=[w for w in ('captcha','age-verification','age_verification','consent','cloudflare','just a moment','access denied','login') if w in low]
    has=[n for n in ('xplayerSettings','videoEntity','videoModel','application/ld+json','<video','<iframe') if n.lower() in low]
    top=[]
    match=re.search(r'window\.initials\s*=\s*(\{.*?\})\s*;?\s*</script>',source,re.S)
    if match:
        try: top=list(json.loads(match.group(1)))[:15]
        except ValueError: top=['(не JSON)']
    return (f'[Страница {urlsplit(base).hostname}{urlsplit(base).path[:40]}: {len(source)} Б; маркеры: {",".join(marks) or "нет"}; '
            f'есть: {",".join(has) or "ничего"}; initials: {",".join(top) or "нет"}]')


def diagnose(url,fetch=None):
    """Печатает только структуру страницы плеера (имена ключей), без значений и cookie."""
    fetch=fetch or (lambda u: read_page(u,follow_external=True))
    trace=[]
    try:
        with public_dns_only(): source,base=fetch(url)
    except Exception as exc:
        print('Страница не прочитана:',type(exc).__name__,str(exc)[:300]); return 1
    print('Итоговый адрес:',base); print('Размер HTML:',len(source))
    low=source.lower()
    print('Маркеры:',', '.join(w for w in ('captcha','age-verification','age_verification','consent','cloudflare','just a moment','access denied','login') if w in low) or 'нет')
    for name in ('window.initials','window.__initials','xplayersettings','videomodel','videoentity','application/ld+json','<video','<iframe'):
        print(f'  {name}:', 'есть' if name in low else 'нет')
    match=re.search(r'window\.initials\s*=\s*(\{.*?\})\s*;?\s*</script>',source,re.S)
    if match:
        try:
            data=json.loads(match.group(1))
            def keys(obj,depth=0):
                if not isinstance(obj,dict) or depth>2: return '…'
                return {k:keys(v,depth+1) for k,v in list(obj.items())[:25]}
            print('Структура window.initials:',json.dumps(keys(data),ensure_ascii=False)[:1500])
        except ValueError: print('window.initials найден, но не разобран как JSON')
    return 0


def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--diagnose',metavar='URL',help='Показать структуру страницы плеера для разбора ошибки экстрактора');ap.add_argument('url',nargs='?');ap.add_argument('--page',action='append',default=[]);ap.add_argument('--html',help='Сохранённая страница или снимок из --bookmarklet');ap.add_argument('--batch',type=Path);ap.add_argument('--out',type=Path,default=None,help='Папка сохранения; если не задана — сохранённая или Documents/Скачано');ap.add_argument('--port',type=int,default=8765);ap.add_argument('--static',action='store_true');ap.add_argument('--quality',choices=['best','1080','720','480','360'],default='best')
    browser_mode=ap.add_mutually_exclusive_group()
    browser_mode.add_argument('--internal',action='store_true',help='Открыть встроенный браузер a-Shell')
    browser_mode.add_argument('--safari',action='store_true',help='Открыть локальную панель в Safari')
    ap.add_argument('--browser',action='store_true',help='Нажимать Load More через Playwright/Chromium на компьютере')
    ap.add_argument('--bookmarklet',action='store_true',help='Вывести адрес закладки для подгрузки и HTML-снимка в браузере телефона')
    ap.add_argument('--max-pages',type=int,default=30,help='Количество страниц каталога за один запуск (по умолчанию 30)')
    ap.add_argument('--panel',action='store_true',help='Открыть панель поиска сразу, без загрузки стартового каталога')
    ap.add_argument('--remember-folder',action='store_true',help='Запомнить явно выбранную --out папку')
    ap.add_argument('--check-storage',action='store_true',help='Проверить папку без запуска сервера')
    args=ap.parse_args()
    if args.bookmarklet:
        print(bookmarklet())
        return
    if args.diagnose:
        if not https(args.diagnose): ap.error('Use HTTPS URL')
        return diagnose(args.diagnose)
    try: out=selected_output(args.out)
    except (OSError,ValueError,TypeError) as exc: ap.error(str(exc))
    if args.remember_folder and args.out is None: ap.error('--remember-folder требует явную --out папку')
    if not 1024<=args.port<=65535: ap.error('Invalid port')
    if args.max_pages<1: ap.error('--max-pages должен быть положительным числом')
    if args.panel and args.static: ap.error('--panel требует локального сервера')
    try:
        verify_storage(out)
        if args.remember_folder: atomic_json(storage_config(),{'folder':str(out)})
        print(f'Папка сохранения: {out} · проверка записи пройдена',flush=True)
        if args.check_storage: return 0
        import bs4
        if not args.static: import yt_dlp
    except (ImportError,OSError,ValueError) as e: ap.error('Предварительная проверка: '+str(e))
    if args.panel:
        # a-Shell exposes an iOS sandbox path; other OSes keep terminal-only default.
        on_ios='/var/mobile/Containers/' in str(Path.home().resolve()) or '/var/mobile/Containers/' in str(Path.cwd().resolve())
        if args.safari and on_ios:
            print('ВНИМАНИЕ: iOS может приостановить a-Shell в Safari. Для устойчивой работы используйте --internal.',flush=True)
        return serve([],[],out,args.port,args.internal or (on_ios and not args.safari),safari=args.safari,search_browser=args.browser,search_max_pages=args.max_pages)
    if args.batch:
        raw=args.batch.read_text(encoding='utf-8-sig')
        batch_quality=args.quality
        if raw.lstrip().startswith('['):
            try:
                entries=json.loads(raw); urls=[e['url'] for e in entries]; batch_quality=[e.get('quality','best') for e in entries]
                if not all(isinstance(q,str) and (q=='best' or q.startswith('id:')) for q in batch_quality): raise ValueError()
            except Exception: ap.error('Invalid JSON selection')
        else: urls=list(dict.fromkeys(u.strip() for u in raw.splitlines() if u.strip()))
        if not urls or not all(https(u) for u in urls): ap.error('Invalid HTTPS list')
        if input('Скачивать только разрешённые материалы? [y/N] ').lower()=='y':
            last={}
            def console(i,d):
                now=time.monotonic()
                if d.get('status')=='downloading' and now-last.get(i,0)<1: return
                last[i]=now
                pct=d.get('percent'); desc=f'{pct:.1f}%' if pct is not None else '—'
                print(f'[{i+1}/{len(urls)}] {d.get("status", "")} {desc} {d.get("error", "")}',flush=True)
            return int(bool(download(urls,out,print,console,batch_quality)))
        print('Отменено: загрузка не подтверждена.',flush=True)
        return 1
    try:
        saved=read_snapshot(args.html) if args.html else None
    except (OSError,ValueError) as exc:
        ap.error(f'Не удалось открыть HTML: {exc}')
    saved_url=saved[1] if saved else None
    url=args.url or saved_url or input('Адрес каталога HTTPS: ').strip()
    if not all(https(u) for u in [url,*args.page]): ap.error('Use HTTPS URLs')
    if saved_url and (not https(saved_url) or saved_url!=url): ap.error('Адрес HTML-снимка не совпадает с адресом каталога')
    rows,warnings=collect(url,args.page,saved,args.browser,args.max_pages)
    if not rows:
        print('Видео не найдены.',*warnings,sep='\n')
        return 1
    Path('video_catalog_v54.html').write_text(render(rows,warnings),encoding='utf-8')
    print('Сохранён video_catalog_v54.html. Найдено:',len(rows),*warnings,sep='\n')
    if not args.static: return serve(rows,warnings,out,args.port,args.internal,safari=args.safari,search_browser=args.browser,search_max_pages=args.max_pages)
    return 0

if __name__=='__main__': raise SystemExit(main())
