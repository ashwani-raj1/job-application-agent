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
def run_once():
    if not all(os.getenv(k) for k in ('GMAIL_TOKEN_JSON','MONGODB_URI')):
        state['last_check']='missing_configuration'
        return
    creds = Credentials.from_authorized_user_info(json.loads(os.environ['GMAIL_TOKEN_JSON']), ['https://www.googleapis.com/auth/gmail.readonly','https://www.googleapis.com/auth/gmail.send'])
    if not creds.valid: creds.refresh(Request())
    service=build('gmail','v1',credentials=creds,cache_discovery=False)
    db=MongoClient(os.environ['MONGODB_URI'],serverSelectionTimeoutMS=10000).get_default_database(default='job_agent')
    db.command('ping')
    state['mongo_ready']=True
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
def health(): return {'service':'job-agent','auto_send':os.getenv('AUTO_SEND','false').lower()=='true','last_check':state['last_check'],'mongo_ready':state.get('mongo_ready',False),'gmail_ready':state.get('gmail_ready',False),'resume_ready':state.get('resume_ready',False)}
