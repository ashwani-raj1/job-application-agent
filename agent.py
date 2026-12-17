import os, re, hashlib, base64, logging, json, asyncio
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from datetime import datetime, timezone
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from bs4 import BeautifulSoup
from fastapi import FastAPI
from contextlib import asynccontextmanager

logging.basicConfig(level=logging.INFO)
ROLES = re.compile(r'react|mern|full[ -]?stack|software (?:developer|engineer)|web develop|devops|frontend|front.end|backend|back.end', re.I)
LEVEL = re.compile(r'intern|fresher|entry.level|graduate|junior|0\s*[-–]\s*[12]\s*years', re.I)
PAID = re.compile(r'\bpaid\b|stipend|salary|\bctc\b|₹|\bINR\b', re.I)
BAD = re.compile(r'unpaid|no stipend|registration fee|training fee|security deposit|pay to apply', re.I)
LOCATION = re.compile(r'remote|dehradun|noida|delhi|gurugram|gurgaon|ncr', re.I)
CONTACT = re.compile(r'(?:send|email|mail|share|forward|submit|apply)[^\n]{0,110}?(?:resume|cv|application|at|to)[^\n]{0,70}?([\w.+-]+@[\w.-]+\.[a-zA-Z]{2,})', re.I)

def candidate(text):
    if not all(p.search(text) for p in (ROLES, LEVEL, PAID, LOCATION)) or BAD.search(text): return None
    emails = {m.lower().rstrip('.') for m in CONTACT.findall(text)}
    if len(emails) != 1: return None
    recipient = emails.pop()
    if re.search(r'linkedin\.com$|noreply|no-reply|unsubscribe|example\.com$', recipient): return None
    return recipient, ROLES.search(text).group(0)

def decode_part(part):
    mime = part.get('mimeType','')
    data = part.get('body',{}).get('data','')
    if data and mime in ('text/plain','text/html'):
        s = base64.urlsafe_b64decode(data+'='*(-len(data)%4)).decode('utf-8','replace')
        return BeautifulSoup(s,'html.parser').get_text(' ',strip=True) if mime=='text/html' else s
    parts = part.get('parts',[])
    plain = [p for p in parts if p.get('mimeType')=='text/plain']
    return '\n'.join(decode_part(p) for p in (plain or parts) if not p.get('filename'))

state={'last_check':'not_configured'}

# Independent, rate-limited discovery. Listings are leads, not authorization to
# email a guessed address. Preserve the publisher's original application link.
import urllib.request
import urllib.parse
from datetime import timedelta

DISCOVERY_SOURCES = {
    'jobicy': 3600,
    'himalayas': 86400,
    'brave_public_posts': 3600,
}
SEARCH_TERMS = ['software developer internship', 'react intern', 'mern intern',
                'full stack intern', 'frontend junior', 'backend junior', 'devops intern']

def public_json(url, params=None, headers=None):
    if params:
        url += '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Accept':'application/json',
        'User-Agent':'JobApplicationAgent/1.1 (personal job discovery)', **(headers or {})})
    with urllib.request.urlopen(req, timeout=20) as response:
        raw=response.read(4*1024*1024+1)
        if len(raw)>4*1024*1024: raise ValueError('Discovery response exceeds limit')
        return json.loads(raw)

def clean_text(x):
    if isinstance(x,list): x=' '.join(map(str,x))
    return BeautifulSoup(str(x or ''),'html.parser').get_text(' ',strip=True)

def date_utc(value):
    try:
        if isinstance(value,(int,float)):
            return datetime.fromtimestamp(value,tz=timezone.utc)
        d=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    except (ValueError,TypeError,OverflowError): return None

def normalize_lead(source, job):
    if source=='jobicy':
        title=clean_text(job.get('jobTitle'))
        company=clean_text(job.get('companyName'))
        description=clean_text(job.get('jobDescription') or job.get('jobExcerpt'))
        location=clean_text(job.get('jobGeo'))
        if not re.search(r'anywhere|worldwide|global|india',location,re.I): return None
        level=clean_text(job.get('jobLevel'))+' '+clean_text(job.get('jobType'))
        url=job.get('url'); date=date_utc(job.get('pubDate'))
        paid=bool(job.get('salaryMin') or job.get('salaryMax')) or bool(PAID.search(description))
    elif source=='himalayas':
        title=clean_text(job.get('title'))
        company=clean_text(job.get('companyName'))
        description=clean_text(job.get('description') or job.get('excerpt'))
        countries=job.get('locationRestrictions') or []
        if countries and not any(re.fullmatch(r'IN|India',clean_text(x),re.I) for x in countries): return None
        location=clean_text(countries) or 'Worldwide'
        level=clean_text(job.get('seniority'))+' '+clean_text(job.get('employmentType'))
        url=job.get('applicationLink'); date=date_utc(job.get('pubDate'))
        expiry=date_utc(job.get('expiryDate'))
        if expiry and expiry<datetime.now(timezone.utc): return None
        paid=bool(job.get('minSalary') or job.get('maxSalary')) or bool(PAID.search(description))
    else:
        title=clean_text(job.get('title')); company=''
        description=clean_text(job.get('description'))
        location='Unverified'; level=''
        url=job.get('url'); date=date_utc(job.get('page_age'))
        paid=bool(PAID.search(description+' '+title))
    if not isinstance(url,str) or urllib.parse.urlsplit(url).scheme!='https': return None
    if not title or not ROLES.search(title+' '+description[:500]): return None
    if not LEVEL.search(title+' '+level+' '+description[:1500]): return None
    if re.search(r'\bsenior\b|\bstaff\b|\bprincipal\b|\blead developer\b|\bmanager\b',title,re.I): return None
    if BAD.search(title+' '+description): return None
    if date and datetime.now(timezone.utc)-date>timedelta(days=7): return None
    if source=='brave_public_posts' and not LOCATION.search(title+' '+description): return None
    return {'_id':hashlib.sha256(url.encode()).hexdigest(),'source':source,
        'title':title[:300],'company':company[:200],'location':location[:200],
        'url':url,'published_at':date,'paid_evidence':paid,
        'status':'review_application_link' if paid else 'verify_compensation',
        'excerpt':description[:2000],'discovered_at':datetime.now(timezone.utc)}

def discover_public_jobs(db):
    counts={}; failures=[]; now=datetime.now(timezone.utc)
    for source, interval in DISCOVERY_SOURCES.items():
        if source=='brave_public_posts' and not os.getenv('BRAVE_SEARCH_API_KEY'):
            counts[source]='key_required'; continue
        # Persist rate limits across restarts. No polling cached feeds every 15 min.
        lock=db.discovery_runs.find_one({'_id':source})
        if lock and lock.get('last_attempt'):
            last=lock['last_attempt'].replace(tzinfo=timezone.utc)
            if (now-last).total_seconds()<interval:
                counts[source]='cached'; continue
        db.discovery_runs.update_one({'_id':source},{'$set':{'last_attempt':now}},upsert=True)
        try:
            if source=='jobicy':
                jobs=public_json('https://jobicy.com/api/v2/remote-jobs',
                   {'count':100,'industry':'engineering'}).get('jobs',[])
            elif source=='himalayas':
                jobs=[]
                for term in ('intern','junior'):
                    jobs.extend(public_json('https://himalayas.app/jobs/api/search',
                      {'q':term,'country':'IN','sort':'recent'}).get('jobs',[]))
            else:
                term=SEARCH_TERMS[int(now.timestamp()//3600)%len(SEARCH_TERMS)]
                jobs=public_json('https://api.search.brave.com/res/v1/web/search',
                    {'q':'site:linkedin.com/posts/ '+term+' hiring India remote resume email',
                     'freshness':'pw','count':20},
                    {'X-Subscription-Token':os.environ['BRAVE_SEARCH_API_KEY']}).get('web',{}).get('results',[])
            added=0; matched=0
            for job in jobs:
                lead=normalize_lead(source,job)
                if not lead: continue
                matched+=1
                update=db.public_job_leads.update_one({'_id':lead['_id']},
                    {'$setOnInsert':lead,'$set':{'last_seen_at':now}},upsert=True)
                if update.upserted_id: added+=1
            db.discovery_runs.update_one({'_id':source},{'$set':{
                'last_success':now,'matched':matched,'new':added,'error':None}})
            counts[source]={'matched':matched,'new':added}
            logging.info('Public discovery %s: scanned=%d matched=%d new=%d',source,len(jobs),matched,added)
        except Exception as exc:
            failures.append(source)
            db.discovery_runs.update_one({'_id':source},{'$set':{'error':type(exc).__name__}})
            logging.warning('Public discovery %s failed: %s',source,type(exc).__name__)
    state['public_discovery']=counts
    state['public_discovery_errors']=failures
    state['public_leads_total']=db.public_job_leads.count_documents({})

def run_once():
    if not os.getenv('MONGODB_URI'):
        state['last_check']='missing_database'
        return
    db=MongoClient(os.environ['MONGODB_URI'],serverSelectionTimeoutMS=10000).get_default_database(default='job_agent')
    db.command('ping')
    state['mongo_ready']=True
    discover_public_jobs(db)
    if not os.getenv('GMAIL_TOKEN_JSON'):
        state['last_check']='public_discovery_only'
        return
    creds = Credentials.from_authorized_user_info(json.loads(os.environ['GMAIL_TOKEN_JSON']), ['https://www.googleapis.com/auth/gmail.readonly','https://www.googleapis.com/auth/gmail.send'])
    if not creds.valid: creds.refresh(Request())
    service=build('gmail','v1',credentials=creds,cache_discovery=False)
    coll=db.applications
    dry=os.getenv('AUTO_SEND','false').lower()!='true'
    resume=Path(os.environ.get('RESUME_PATH','/app/resume.pdf'))
    resume_bytes=resume.read_bytes() if resume.is_file() else b''
    resume_id=os.getenv('RESUME_GMAIL_MESSAGE_ID')
    if resume_id:
        source=service.users().messages().get(userId='me',id=resume_id,format='full').execute()
        def pdf_parts(part):
            if part.get('mimeType')=='application/pdf' and part.get('filename'):
                yield part
            for child in part.get('parts',[]): yield from pdf_parts(child)
        parts=list(pdf_parts(source['payload']))
        if len(parts)!=1: raise RuntimeError('Expected one private resume attachment')
        body=parts[0].get('body',{})
        data=body.get('data') or service.users().messages().attachments().get(userId='me',messageId=resume_id,id=body['attachmentId']).execute()['data']
        resume_bytes=base64.urlsafe_b64decode(data+'='*(-len(data)%4))
    state['resume_ready']=resume_bytes.startswith(b'%PDF-')
    if not dry and not state['resume_ready']: raise RuntimeError('Verified PDF resume required')
    query=os.getenv('GMAIL_QUERY','newer_than:2d (from:linkedin.com OR label:job-leads)')
    rows=service.users().messages().list(userId='me',q=query,maxResults=100).execute().get('messages',[])
    state['gmail_ready']=True
    sent=0
    for row in rows:
        if sent>=5: break
        item=service.users().messages().get(userId='me',id=row['id'],format='full').execute()
        headers={h['name'].lower():h['value'] for h in item['payload'].get('headers',[])}
        sender=parseaddr(headers.get('from',''))[1].lower()
        if not sender.endswith(('@linkedin.com','.linkedin.com')) and not os.getenv('ALLOW_LABELLED_LEADS','false').lower()=='true': continue
        match=candidate(decode_part(item['payload']))
        if not match: continue
        recipient,role=match
        key=hashlib.sha256(recipient.encode()).hexdigest()
        if coll.find_one({'_id':key}): continue
        previous=service.users().messages().list(userId='me',q=f'in:sent to:{recipient}',maxResults=1).execute().get('messages',[])
        if previous: continue
        if dry:
            logging.info('DRY RUN candidate: %s | %s',recipient,role)
            continue
        try: coll.insert_one({'_id':key,'recipient':recipient,'role':role,'source_id':row['id'],'status':'sending','at':datetime.now(timezone.utc)})
        except DuplicateKeyError: continue
        msg=EmailMessage(); msg['To']=recipient; msg['Subject']=f'Application for {role.title()} opportunity – {os.getenv("APPLICANT_NAME","Ashwani Raj")}'
        msg.set_content(f'Dear Hiring Team,\n\nI am writing to express my interest in your {role} opportunity. Please find my resume attached for your consideration. I would welcome the chance to discuss how my skills and projects align with your requirements.\n\nThank you for your time.\n\nRegards,\n{os.getenv("APPLICANT_NAME","Ashwani Raj")}')
        msg.add_attachment(resume_bytes,maintype='application',subtype='pdf',filename='Ashwani_Raj_Resume.pdf')
        try:
            result=service.users().messages().send(userId='me',body={'raw':base64.urlsafe_b64encode(msg.as_bytes()).decode()}).execute()
            coll.update_one({'_id':key},{'$set':{'status':'sent','gmail_id':result['id']}}); sent+=1
        except Exception:
            coll.update_one({'_id':key},{'$set':{'status':'uncertain_review_required'}})
            logging.error('Send failed or uncertain; automatic retry disabled')
    state['last_check']='completed'
    logging.info('Confirmed sends: %d',sent)

async def loop():
    while True:
        try: await asyncio.to_thread(run_once)
        except Exception as exc:
            state['last_check']='error'
            logging.error('Monitor failed: %s',type(exc).__name__)
        await asyncio.sleep(max(300,int(os.getenv('POLL_SECONDS','900'))))

@asynccontextmanager
async def lifespan(app):
    task=asyncio.create_task(loop())
    yield
    task.cancel()
app=FastAPI(lifespan=lifespan)
@app.get('/health')
def health(): return {'service':'job-agent','auto_send':os.getenv('AUTO_SEND','false').lower()=='true','last_check':state['last_check'],'mongo_ready':state.get('mongo_ready',False),'gmail_ready':state.get('gmail_ready',False),'resume_ready':state.get('resume_ready',False),'public_discovery':state.get('public_discovery',{}),'public_discovery_errors':state.get('public_discovery_errors',[]),'public_leads_total':state.get('public_leads_total',0)}
