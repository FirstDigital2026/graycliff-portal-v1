"""Extract nonfinancial NTP facts; retain commercial source files for office use."""
from __future__ import annotations
import io,json,re,zipfile,hashlib,subprocess,sys,tempfile,os,logging,threading,time
from contextlib import contextmanager
from pathlib import PurePath
from email import policy
from email.parser import BytesParser
import graph_import as graph

FACTS_COLUMN='Portal Field Instructions'
FILES_COLUMN='Portal Field Files'
REVIEW_COLUMN='Portal Field Document Review'
POLICY_VERSION='field-v7'
MAX_CELL=3900
BOARDS=(2515846899388292,8067039099834244)
PHOTOS=('.jpg','.jpeg','.png','.webp','.gif','.heic')
PRIVATE_NAME=re.compile(r'(?<![a-z])(?:NTP|PO|private|pricing|payroll|payout|estimate|quote)(?![a-z])|rate.?card|billing|invoice|remittance|purchase.?order|notice.?to.?proceed',re.I)
REVIEW_TAG='[Field files] '
LOG=logging.getLogger(__name__)
LOCK=threading.RLock()
FINANCIAL=re.compile(r'\b(?:PO\s*Amount|P\.?O\.?\s*(?:Amount|Value|Total)|Purchase\s*Order\s*Amount|Unit\s*(?:Rate|Price)|(?:Total|Extended)\s*(?:Price|Cost|Amount)|Sub\s*Payout|Emp\s*Payout|Invoice\s*Total)\b|[$£€]\s*\d',re.I)
NTP=re.compile(r'\b(?:NTP|Notice\s+to\s+Proceed)\b',re.I)
FACT_KEYS=('prism','workOrder','purchaseOrder','constructionType','coordinator','workOrderDate','estimatedCompletion','vendor','issuedBy','jobName','address','cityStateZip','siteContact','sitePhone','comments','permitNotice')
LABELS={'prism':r'PRISM\s+ID','workOrder':r'Work\s+Order\s*#','purchaseOrder':r'PO\s*#','_price':r'PO\s*Amount','constructionType':r'Const\s*Type','coordinator':r'Const\s*Coordinator','workOrderDate':r'Work\s*Order\s*Date','estimatedCompletion':r'Est\.?\s*Completion','vendor':r'Vendor\s*Name','issuedBy':r'Issued\s*By','comments':r'Comments'}
LABEL_RE=re.compile(r'(?P<label>'+'|'.join('(?P<'+k+'>'+v+')' for k,v in LABELS.items())+r')\s*:',re.I)

def pdf_text(raw):
    """Untrusted PDFs run in a disposable, memory-limited process, never the web worker."""
    if len(raw)>8*1024*1024:return ''
    program='''
import io,sys
try:
 import resource
 resource.setrlimit(resource.RLIMIT_AS,(128*1024*1024,128*1024*1024))
 resource.setrlimit(resource.RLIMIT_CPU,(8,8))
 from pypdf import PdfReader
 reader=PdfReader(io.BytesIO(sys.stdin.buffer.read(8*1024*1024+1)))
 if len(reader.pages)>60:sys.exit(0)
 parts=[];size=0
 for page in reader.pages:
  value=page.extract_text(extraction_mode='layout') or '';size+=len(value)
  if size>200000:sys.exit(0)
  parts.append(value)
 sys.stdout.write('\\n'.join(parts))
except (Exception,MemoryError):sys.exit(0)
'''
    try:
        result=subprocess.run([sys.executable,'-c',program],input=raw,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=12)
        return result.stdout.decode('utf-8',errors='replace') if result.returncode==0 and len(result.stdout)<800000 else ''
    except (OSError,subprocess.TimeoutExpired):return ''

def safe_text(value):
    lines=[]
    for line in str(value or '').splitlines():
        if FINANCIAL.search(line):continue
        line=re.sub(r'\s+',' ',line).strip()
        if line:lines.append(line)
    return '\n'.join(lines)[:5000]

def ntp_facts(text, expected_work_order=''):
    if not (re.search(r'Work\s+Order\s*#?\s*:',text,re.I) and re.search(r'PRISM\s+ID\s*:',text,re.I)):return {}
    matches=list(LABEL_RE.finditer(text));out={}
    for i,m in enumerate(matches):
        key=next((k for k in LABELS if m.group(k) is not None),None)
        if key=='_price':continue
        # Stop at the next field label or first line break. Never join the amount row into another field.
        value=text[m.end():matches[i+1].start() if i+1<len(matches) else len(text)]
        value=value.splitlines()[0] if value.splitlines() else ''
        out[key]=safe_text(value)[:500]
    if expected_work_order and out.get('workOrder') and out['workOrder']!=str(expected_work_order):return {}
    lines=text.splitlines()
    for i,line in enumerate(lines):
        if 'Job Address' in line and 'Site Contact' in line and 'Site Phone' in line:
            positions=[line.lower().find('job'),line.find('Job Address'),line.find('Site Contact'),line.find('Site Phone')]
            if positions[0]<positions[1]<positions[2]<positions[3]:
                body=[l for l in lines[i+1:i+8] if l.strip() and not re.search(r'Please do not|Comments\s*:',l,re.I)]
                if body:
                    first=body[0];parts=[first[positions[n]:positions[n+1] if n<3 else None].strip() for n in range(4)]
                    for key,value in zip(('jobName','address','siteContact','sitePhone'),parts):
                        if value:out[key]=safe_text(value)[:250]
                    # PDF layout text can shift a phone left of its column header.
                    phone=re.search(r'(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?:\s*(?:ext\.?|x)\s*\d+)?',first[positions[2]:],re.I)
                    if phone:
                        start=positions[2]+phone.start();out['sitePhone']=phone.group().strip()
                        out['siteContact']=safe_text(first[positions[2]:start])[:250]
                    else:out.pop('sitePhone',None)
                    for l in body[1:]:
                        city=l[positions[1]:positions[2]].strip()
                        if re.search(r'\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b',city,re.I):out['cityStateZip']=safe_text(city);break
            break
    notice=re.search(r'Please\s+do\s+not\s+start\s+work[^\n]+',text,re.I)
    if notice:out['permitNotice']=safe_text(notice.group())[:500]
    for key in ('prism','workOrder','purchaseOrder'):
        if key in out and not re.fullmatch(r'\d{4,18}',out[key]):out.pop(key)
    return {k:v for k,v in out.items() if k in FACT_KEYS and v and not FINANCIAL.search(v)}

def normalize_id(value):
    return str(int(value)) if isinstance(value,(int,float)) else str(value or '')

def documents(raw, name, depth=0):
    if depth>2 or len(raw)>30*1024*1024:return []
    if name.lower().endswith('.pdf'):
        text=pdf_text(raw)
        return [(name,text,raw)] if text else []
    if name.lower().endswith('.zip'):
        result=[]
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if len(z.infolist())>100 or sum(i.file_size for i in z.infolist())>50*1024*1024:return []
                for item in z.infolist():
                    if not item.is_dir() and item.filename.lower().endswith(('.pdf','.zip')):
                        result+=documents(z.read(item),item.filename,depth+1)
        except (zipfile.BadZipFile,RuntimeError):pass
        return result
    return []

def email_text(raw):
    m=BytesParser(policy=policy.default).parsebytes(raw);parts=[str(m.get('Subject',''))]
    for part in m.walk():
        if part.get_content_type() in ('text/plain','text/html') and part.get_content_disposition()!='attachment':
            try:parts.append(graph._plain_text(part.get_content()))
            except (LookupError,UnicodeError,AttributeError):pass
    return '\n'.join(parts)

def scan_text(raw,pdf=False):
    # All rendering is bounded and outside the web worker. Share the existing
    # OCR lock with billing so neither task can start a second OCR worker.
    from pathlib import Path
    import fcntl
    with open(Path(tempfile.gettempdir())/'graycliff-commercial-ocr.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(prefix='field-review-') as folder:
            root=Path(folder);source=root/('source.pdf' if pdf else 'source.image');source.write_bytes(raw)
            program='''
import sys,json,resource
from pathlib import Path
resource.setrlimit(resource.RLIMIT_AS,(220*1024*1024,220*1024*1024))
resource.setrlimit(resource.RLIMIT_CPU,(20,20))
root=Path(sys.argv[1]);pdf=sys.argv[2]=='pdf';items=[]
if pdf:
 import pypdfium2 as p
 doc=p.PdfDocument(root/'source.pdf')
 if len(doc)>12:raise ValueError('Too many pages')
 pages=range(len(doc))
else:pages=range(1)
for i in pages:
 if pdf:
  page=doc[i];w,h=page.get_size();bitmap=page.render(scale=min(2,1800/max(w,h)));im=bitmap.to_pil()
 else:
  from PIL import Image
  im=Image.open(root/'source.image');im.thumbnail((1800,1800))
 path=root/('page-'+str(i)+'.png');im.convert('RGB').save(path);w,h=im.size;im.close()
 if pdf:bitmap.close();page.close()
 items.append(dict(page=i+1,path=str(path),lowPath=str(path),width=w,height=h,lowWidth=w,lowHeight=h))
(root/'manifest.json').write_text(json.dumps(items))
'''
            subprocess.run([sys.executable,'-c',program,str(root),'pdf' if pdf else 'image'],capture_output=True,timeout=30,check=True)
            result=subprocess.run(['node','--max-old-space-size=128',str(Path(__file__).with_name('commercial_ocr.cjs')),str(root/'manifest.json')],capture_output=True,text=True,timeout=120,check=True)
            return '\n'.join(p['text'] for p in json.loads(result.stdout))

def image_text(raw):return scan_text(raw)

def document_is_private(text):
    return bool(FINANCIAL.search(text) or ntp_facts(text) or re.search(r'Notice\s+to\s+Proceed',text,re.I))

def spreadsheet_text(raw):
    # Read shared strings AND inline strings; never execute workbook macros.
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        members=[i for i in z.infolist() if i.filename.startswith('xl/') and i.filename.endswith('.xml')]
        if sum(i.file_size for i in members)>20*1024*1024:raise ValueError('Workbook too large to review')
        return '\n'.join(' '.join(ET.fromstring(z.read(i)).itertext()) for i in members)

def classify(name, raw, ntp_source=False):
    ext=PurePath(name).suffix.lower()
    if PRIVATE_NAME.search(name):return 'office','NTP or commercial source document'
    if re.search(r'(?:graycliff-logo|logo-tag|facebook|linkedin|twitter)',name,re.I):return 'office','Email signature graphic'
    if ext in ('.zip','.msg','.eml'):
        if ext=='.eml':
            text=email_text(raw)
            if not NTP.search(text) and not FINANCIAL.search(text):return 'preview','Nonfinancial email preview; original NTP attachments stay with office'
        return 'office','Original email or package retained by office'
    if ext=='.pdf':
        if re.search(r'(?:after|before).?fiber|overview.*fiber|schematic.*fiber|FWM|site.?plans?|traffic.?control|permit|\d{6,}_DETAIL|markup|splice.?map|as.?built.?map|fiber.?map|design|drawing|technical|test.?result',name,re.I):return 'field','Technical map, permit or test document; customer project-cost figures are permitted'
        text=pdf_text(raw)
        if ntp_facts(text):return 'office','Original NTP; pricing-free work order copy is released separately'
        if re.search(r'First\s+Digital',text,re.I) and re.search(r'\b(?:Invoice|Unit\s+(?:Rate|Price)|Sub\s*Payout|Emp\s*Payout|Billing|Payroll)\b',text,re.I):return 'office','First Digital billing document'
        if len(text.strip())>30 or re.search(r'after.?fiber|splice|as.?built|fiber.?map|design|drawing|technical|test.?result',name,re.I):return 'field','Technical job document; customer project-cost figures are permitted'
        return 'field','Job PDF; First Digital billing and original NTP documents are excluded separately'
    if ext in ('.jpg','.jpeg','.png','.webp','.gif','.heic'):
        if not ntp_source:return 'field','Field photo'
        try:text=image_text(raw)
        except Exception:return 'review','Image could not be checked for NTP or pricing'
        return ('office','NTP or pricing image') if document_is_private(text) else ('field','Nonfinancial image')
    if ext in ('.xlsx','.xlsm','.xls'):
        try:text=spreadsheet_text(raw)
        except Exception:return 'review','Spreadsheet could not be checked for NTP or pricing'
        private=document_is_private(text)
        return ('office','First Digital pricing workbook') if private else ('field','Job workbook; upstream project figures are permitted')
    if ext in ('.kml','.kmz'):return 'field','Geographic job map'
    if ext=='.docx':
        try:
            import xml.etree.ElementTree as ET
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                item=z.getinfo('word/document.xml')
                if item.file_size>5*1024*1024:raise ValueError('Document too large')
                text=' '.join(ET.fromstring(z.read(item)).itertext())
        except Exception:return 'review','Word document could not be read'
        private=document_is_private(text)
        return ('office','First Digital billing document') if private else ('field','Job instructions or correspondence')
    if ext in ('.sor',):return 'field','Field test file'
    if ext in ('.txt','.csv'):
        text=raw.decode('utf-8',errors='replace')
        if not document_is_private(text):return 'field','Nonfinancial field text'
    return 'review','Office review required before field release'

def _part(index):
    return FILES_COLUMN if index==1 else f'{FILES_COLUMN} {index}'

def _extended():
    return os.getenv('FIELD_POLICY_PARTS_ENABLED')=='1'

def _json(value):
    return json.dumps(value,separators=(',',':'))

def _object(value):
    try:parsed=json.loads(value or '{}')
    except (TypeError,ValueError):return {}
    return parsed if isinstance(parsed,dict) else {}

def read_policy(values):
    """Join only declared pages. A damaged page schedules a fresh classification."""
    first=_object(values.get(FILES_COLUMN))
    count=first.get('_parts',1)
    if type(count) is not int or not 1<=count<=100:
        count=1
        first.pop('_version',None)
    for index in range(2,count+1):
        page=_object(values.get(_part(index)))
        if not page:first.pop('_version',None)
        for aid,item in page.items():
            if not aid.isdecimal() or aid in first:
                first.pop('_version',None)
                continue
            first[aid]=item
    for aid,item in list(first.items()):
        if aid.startswith('_'):continue
        if not aid.isdecimal() or not isinstance(item,dict) or item.get('mode') not in ('office','review','preview','field'):
            first.pop(aid,None)
            first.pop('_version',None)
    return first

def _pack(policy,values,ntp,held=False):
    """Keep restrictions and existing approvals in the legacy cell first."""
    primary=_object(values.get(FILES_COLUMN))
    meta={'_version':POLICY_VERSION}
    if ntp:meta['_ntp']=True
    if held:meta['_held']=True
    entries={aid:{'mode':entry['mode']} for aid,entry in policy.items()}
    if len(_json({**meta,**entries}))<=MAX_CELL:
        chunks=[{**meta,**entries}]
    else:
        # Reserve the largest possible part-count header before filling page 1.
        chunks=[dict(meta,_parts=100)]
        def priority(aid):
            return (entries[aid]['mode'] not in ('office','review'),aid not in primary)
        used=len(_json(chunks[0]))
        for aid in sorted(entries,key=priority):
            cost=len(_json({aid:entries[aid]}))-1
            if used+cost>MAX_CELL:
                if entries[aid]['mode'] in ('office','review') and not _extended():
                    raise ValueError('Private restrictions would exceed the primary visibility cell.')
                if len(chunks)>=100:raise ValueError('Too many field document pages.')
                chunks.append({})
                used=2
            chunks[-1][aid]=entries[aid]
            used+=cost
        chunks[0]['_parts']=len(chunks)
    update={_part(i):_json(chunk) for i,chunk in enumerate(chunks,1)}
    for key,value in values.items():
        if value and re.fullmatch(re.escape(FILES_COLUMN)+r' (?:[2-9]|[1-9]\d|100)',str(key)) and key not in update:
            update[key]=''
    return update,len(chunks),sum(map(len,chunks[1:]))

def _row(sheet,rid):
    cols={int(c['id']):c['title'] for c in sheet['columns']}
    row=next((r for r in sheet['rows'] if int(r['id'])==int(rid)),None)
    if row is None:raise ValueError('Operational row was removed.')
    values={cols.get(int(c['columnId'])):c.get('value','') for c in row['cells']}
    if 'Task Name' in cols.values():values.setdefault('Task Name','')
    return row,values

def _protected(values):
    status=str(values.get('Status') or '').strip().casefold()
    if not str(values.get('Task Name',values.get('Portal Work Order')) or '').strip():return True
    return bool(str(values.get('Archived') or '').casefold() not in ('','false','no','0')
                or values.get('Portal Original Job Key') or values.get('Portal Billing Status')=='Submitted'
                or re.search(r'\b(?:archived?|history|completed?|billed|cancel\w*|closed|deleted|duplicate)\b',status))

def _held(values):
    status=str(values.get('Status') or '').strip().casefold()
    return status in ('on hold','held','hold') or (
        status in ('','available') and bool(re.search(r'pending|postponed|not ready',
            str(values.get('Due Date') or '')+' '+str(values.get('Notes') or ''),re.I)))

def _review(values,notice=''):
    """Preserve unrelated source-file follow-up and manual office instructions."""
    prior=str(values.get(REVIEW_COLUMN) or '')
    lines=[line for line in prior.splitlines() if not line.startswith(REVIEW_TAG) and
           line!='Field-document extraction needs office review. Original source files remain office-only.']
    if notice:lines.append(REVIEW_TAG+notice)
    return '\n'.join(lines)

def ensure_columns(store,sid,parts=1):
    sheet=store.get_sheet(sid,force=True)
    known={c['title'] for c in sheet['columns']}
    required=[FACTS_COLUMN,FILES_COLUMN,REVIEW_COLUMN]+[_part(i) for i in range(2,parts+1)]
    missing=[{'title':name,'type':'TEXT_NUMBER','index':len(known)} for name in required if name not in known]
    if missing:
        store.add_columns(sid,missing)
        sheet=store.get_sheet(sid,force=True)
        if set(required)-{c['title'] for c in sheet['columns']}:
            raise ValueError('Field document columns could not be verified.')
    return sheet

@contextmanager
def _locked():
    with LOCK:
        if os.name=='nt':
            yield
            return
        import fcntl
        with open(os.path.join(tempfile.gettempdir(),'graycliff-field-review.lock'),'a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            yield

def sync_row(store,sid,rid,force=False):
    with _locked():
        return _sync_row(store,sid,rid,force)

def refresh_job_documents(store,sid,rid,*,expected_title,allow_held=False,force=False):
    """Refresh one confirmed operational job only. Held jobs get no new uploads or facts."""
    if int(sid) not in BOARDS or not str(expected_title or '').strip():
        raise ValueError('An active board and an exact job title are required.')
    with _locked():
        return _sync_row(store,int(sid),int(rid),force,expected_title=expected_title,allow_held=allow_held)

def _same_job(before,after):
    return not _protected(after) and all(before.get(key,'')==after.get(key,'') for key in
               ('Task Name','Portal Intake Key','Status','Portal Work Order','Portal NTP Due Date',
                'Notes','Due Date','Work Order Number',FACTS_COLUMN,FILES_COLUMN,REVIEW_COLUMN)) and all(
                before.get(key,'')==after.get(key,'') for key in set(before)|set(after)
                if str(key).startswith(FILES_COLUMN+' '))

def _source_mode(name,raw,is_ntp):
    """A technical-looking name cannot override pricing or NTP content."""
    if not name.strip():return 'office','Unnamed file requires office review'
    ext=PurePath(name).suffix.lower()
    if ext=='.pdf' and not PRIVATE_NAME.search(name):
        text=pdf_text(raw)
        if not text.strip():
            try:text=scan_text(raw,pdf=True)
            except Exception:return 'review','Unreadable PDF'
        if not text.strip():return 'review','Unreadable PDF'
        if document_is_private(text):return 'office','Original NTP or financial document'
        if re.search(r'First\s+Digital',text,re.I) and re.search(r'\b(?:Invoice|Billing|Payroll)\b',text,re.I):
            return 'office','Private billing document'
        return 'field','Technical job document'
    return classify(name,raw,is_ntp)

def _sync_row(store,sid,rid,force=False,*,expected_title=None,allow_held=False):
    row,values=_row(store.get_sheet(sid,force=True),rid)
    held=_held(values)
    if expected_title is not None and (values.get('Task Name')!=expected_title or _protected(values)
                                       or held and not allow_held):
        raise ValueError('Job title, board status or hold did not match the requested refresh.')
    if _protected(values) or held and not (allow_held and expected_title):
        return {'facts':0,'files':0,'officeOnly':len(row.get('attachments',[])),
                'review':values.get(REVIEW_COLUMN) or '','skipped':True}
    old=read_policy(values)
    facts=_object(values.get(FACTS_COLUMN))
    released=bool(old.get('_held') and not held)
    retry_copy=not held and any(line.startswith(REVIEW_TAG) and 'NTP copy unavailable.' in line
                                for line in str(values.get(REVIEW_COLUMN) or '').splitlines())
    cached=not force and not released and old.get('_version')==POLICY_VERSION
    files=sorted(store.list_row_attachments(sid,rid),key=lambda a:(a.get('createdAt') or '',str(a['id'])))
    ids={str(a['id']) for a in files}
    if len(ids)!=len(files) or not {str(a['id']) for a in row.get('attachments',[])}.issubset(ids):
        raise ValueError('Attachment list incomplete. Retry the review.')
    is_ntp=bool(values.get('Portal NTP Due Date') or values.get('Portal Work Order') or
                values.get('Work Order Number') or facts.get('workOrder') or facts.get('prism')
                or old.get('_ntp') or re.search(r'(?<![a-z])NTP(?![a-z])|PO\s*Amount',str(values.get('Notes') or ''),re.I)
                or any(NTP.search(str(a.get('name') or '')) for a in files))
    # Check original messages first, retaining only their bounded text between files.
    email_bodies={}
    for a in files:
        aid=str(a['id'])
        if not str(a.get('name') or '').lower().endswith('.eml'):continue
        if cached and old.get(aid,{}).get('mode') in ('office','preview') and '_ntp' in old:continue
        try:
            raw,_,_=store.download_attachment(sid,a['id'])
            body=email_text(raw)
            if not body.strip():raise ValueError('Unreadable email')
            private=bool(NTP.search(body) or FINANCIAL.search(body))
            is_ntp=is_ntp or private
            email_bodies[aid]=(safe_text(body),not private)
            del raw,body
        except Exception:
            # Unknown original context also requires checking accompanying photos.
            is_ntp=True
    policy_map={}
    extracted={}
    warnings=[]
    digests={m[1] for a in files if (m:=re.search(r'-([0-9a-f]{10})\.pdf$',str(a.get('name') or ''),re.I))}
    for a in files:
        aid=str(a['id'])
        name=str(a.get('name') or '')
        ext=PurePath(name).suffix.lower()
        previous=old.get(aid,{}).get('mode')
        needs_copy=retry_copy and ext=='.pdf' and NTP.search(name)
        if previous=='office' and (held or not (force or released or needs_copy)):
            policy_map[aid]={'mode':'office'}
            continue
        if cached and previous in ('field','preview') and not PRIVATE_NAME.search(name) and not (
                ext in PHOTOS and is_ntp and not old.get('_ntp')):
            policy_map[aid]={'mode':previous}
            continue
        raw=b''
        if ext=='.eml' and aid not in email_bodies:
            mode='review'
        elif ext=='.eml':
            body,preview=email_bodies[aid]
            mode='preview' if preview and not PRIVATE_NAME.search(name) else 'office'
            if body and not held and not PRIVATE_NAME.search(name):
                prior=str(facts.get('comments') or '')
                if body not in prior:facts['comments']=(prior+'\n'+body).strip()[:2500]
        elif not name.strip() or a.get('attachmentType','FILE')!='FILE':
            mode='review'
        elif ext=='.pdf' and NTP.search(name) and not PRIVATE_NAME.search(NTP.sub('',name)):
            mode='office'
            if not held:
                try:
                    from field_pdf import prepare
                    raw,_,_=store.download_attachment(sid,a['id'])
                    clean,_=prepare(raw)
                    if not clean:raise ValueError('Empty field work order')
                    copy='Field-Work-Order-'+normalize_id(values.get('Portal Work Order') or rid)+'-'+hashlib.sha256(raw).hexdigest()[:10]+'.pdf'
                    extracted[copy]=clean
                except Exception:
                    warnings.append('NTP copy unavailable. Check the original privately.')
        elif PRIVATE_NAME.search(name) or ext in ('.msg','.zip') and held:
            mode='office'
        else:
            try:
                if ext not in (*PHOTOS,'.sor') or is_ntp:
                    raw,_,_=store.download_attachment(sid,a['id'])
                    if not raw:raise ValueError('Empty document')
                mode,_=_source_mode(name,raw,is_ntp)
            except Exception:
                mode='review'
        if previous=='office':mode='office'
        policy_map[aid]={'mode':mode}
        if held or not raw:continue
        if ext=='.zip' or ext=='.pdf' and mode=='office' and NTP.search(name):
            for member,text,data in documents(raw,name):
                found=ntp_facts(text,normalize_id(values.get('Portal Work Order')))
                if found:facts.update(found)
                if ext!='.zip' or document_is_private(text) or classify(member,data,is_ntp)[0]!='field':continue
                digest=hashlib.sha256(data).hexdigest()[:10]
                if digest in digests:continue
                safe='Field-'+PurePath(member).stem[:80]+'-'+digest+'.pdf'
                extracted[safe]=data
                digests.add(digest)
    if extracted:
        # Never approve an attachment solely by a matching filename.
        if not _same_job(values,_row(store.get_sheet(sid,force=True),rid)[1]):
            raise ValueError('Job changed before preparing field copies.')
        existing={a.get('name') for a in files}
        for name,data in extracted.items():
            if name not in existing:
                store.attach_file_to_row(sid,rid,filename=name,mime_type='application/pdf',data=data)
        confirmed=set()
        for a in store.list_row_attachments(sid,rid):
            aid=str(a['id'])
            name=a.get('name')
            if name not in extracted:continue
            raw,_,_=store.download_attachment(sid,a['id'])
            if raw!=extracted[name] or old.get(aid,{}).get('mode')=='office':
                policy_map[aid]={'mode':'office'}
                warnings.append('A generated document needs verification.')
                continue
            policy_map[aid]={'mode':'field'}
            confirmed.add(name)
        if confirmed!=set(extracted):warnings.append('A field copy could not be confirmed.')
    facts={k:safe_text(v) for k,v in facts.items() if k in FACT_KEYS and v and not FINANCIAL.search(str(v))}
    update,parts,overflow=_pack(policy_map,values,is_ntp,held)
    if not held:
        if len(_json(facts))<=MAX_CELL:
            update[FACTS_COLUMN]=_json(facts)
        else:
            warnings.append('Field instructions exceed the cell limit. Check the retained original.')
    pending=sum(entry['mode']=='review' for entry in policy_map.values())
    if pending:warnings.append(f'{pending} attachment(s) need review before release.')
    if overflow and not _extended():
        warnings.append(f'{overflow} additional file(s) require the extended portal reader.')
    review=_review(values,' '.join(dict.fromkeys(warnings)))
    if len(review)>MAX_CELL:raise ValueError('Review notes too long. Retained office notes unchanged.')
    update[REVIEW_COLUMN]=review
    # Recheck the hold, identity and manual edits after any long download or OCR.
    current_row,current=_row(ensure_columns(store,sid,parts),rid)
    if not _same_job(values,current):raise ValueError('Job changed during document review. Retry the row.')
    if any(str(a['id']) not in policy_map for a in current_row.get('attachments',[])):
        raise ValueError('An attachment arrived during review. Retry the row.')
    if any(len(value)>MAX_CELL for value in update.values()):
        raise ValueError('Oversized field document metadata.')
    if any(current.get(key,'')!=value for key,value in update.items()):
        store.update_row(sid,rid,update)
    return {'facts':len(facts),'files':len(policy_map),'parts':parts,'overflow':overflow,
            'officeOnly':sum(p['mode'] in ('office','review') for p in policy_map.values()),
            'pending':pending,'review':review}

def _backfill_priority(store,sid,row,values):
    if _protected(values) or _held(values):return None
    policy=read_policy(values)
    attachments=row.get('attachments') or []
    if len(attachments)>=100:
        # An embedded row can itself expose only the first page.
        attachments=store.list_row_attachments(sid,row['id'])
    ids={str(a['id']) for a in attachments}
    missing=ids-{key for key in policy if key.isdecimal()}
    needs_review=any(isinstance(v,dict) and v.get('mode')=='review' for v in policy.values())
    review=str(values.get(REVIEW_COLUMN) or '')
    if missing:
        return 0 if (values.get('Portal Job Type')=='CRQ' or values.get('Portal CRQ ID')
                     or re.search(r'\bCRQ',str(values.get('Task Name') or ''),re.I)) else 1
    if policy.get('_held'):return 1
    if policy.get('_version')!=POLICY_VERSION:return 2
    if not policy.get('_ntp') and (values.get('Portal Work Order') or values.get('Portal NTP Due Date')
            or values.get('Work Order Number')) and any(
            PurePath(str(a.get('name') or '')).suffix.lower() in PHOTOS for a in attachments):return 1
    if needs_review or REVIEW_TAG+'Retry' in review or 'NTP copy unavailable.' in review or (
            'extended portal reader' in review and _extended()):return 3
    return None

def _report_failure(store,sid,rid,values):
    try:
        current=_row(store.get_sheet(sid,force=True),rid)[1]
        if not _same_job(values,current) or _held(current):return
        review=_review(current,'Retry needed. Attachment visibility could not be verified.')
        if review!=current.get(REVIEW_COLUMN) and len(review)<=MAX_CELL:
            store.update_row(sid,rid,{REVIEW_COLUMN:review})
    except Exception:
        LOG.warning('Could not record field review warning for row %s',rid)

def backfill(store,limit=1):
    """Age candidates on both boards. A stuck review cannot consume every run."""
    if limit<1:return 0
    queue=vars(store).setdefault('_field_pending',{})
    candidates=[]
    now=time.monotonic()
    seen=set()
    for sid in BOARDS:
        try:sheet=store.get_sheet(sid,force=True)
        except Exception:
            LOG.warning('Field visibility board unavailable: %s',sid)
            continue
        cols={int(c['id']):c['title'] for c in sheet['columns']}
        for row in sheet['rows']:
            rid=row.get('id')
            if not rid:continue
            key=(sid,rid)
            values={cols.get(int(c['columnId'])):c.get('value','') for c in row.get('cells',[])}
            values.setdefault('Task Name','')
            try:
                priority=_backfill_priority(store,sid,row,values)
            except Exception:
                LOG.warning('Field file listing unavailable for row %s',rid)
                _report_failure(store,sid,rid,values)
                continue
            if priority is None:continue
            seen.add(key)
            first,retry_at,prior=queue.setdefault(key,(now,0,priority))
            if retry_at>now and priority>=prior:continue
            # Each two-minute wait improves the row's priority. Failed rows
            # return at the back after a cooldown, never at the front.
            candidates.append((first+priority*120,first,sid,rid,values,priority))
    for key in set(queue)-seen:queue.pop(key,None)
    done=attempts=0
    for _,_,sid,rid,values,priority in sorted(candidates,key=lambda entry:entry[:2]):
        attempts+=1
        queue.pop((sid,rid),None)
        try:
            result=sync_row(store,sid,rid)
            if isinstance(result,dict) and (result.get('pending') or 'NTP copy unavailable.' in result.get('review','')):
                queue[(sid,rid)]=(now,now+1800,3)
            done+=1
        except Exception:
            queue[(sid,rid)]=(now,now+300,priority)
            LOG.warning('Field document migration failed for row %s',rid)
            _report_failure(store,sid,rid,values)
        if done>=limit or attempts>=limit+2:break
    return done

def install(app,store):
    module=sys.modules.get(app.import_name)
    scheduler=getattr(module,'scheduler',None)
    if scheduler:
        from datetime import datetime,timedelta,timezone
        from memory_runtime import background_job
        scheduler.add_job(background_job(lambda:backfill(store),store),'interval',minutes=2,id='field_document_visibility_v2',replace_existing=True,max_instances=1,next_run_time=datetime.now(timezone.utc)+timedelta(seconds=20))
    import os,time,hmac
    from flask import request,jsonify
    path='/api/portal/field-review'
    @app.post(path)
    def portal_field_review():
        raw=request.get_data();ts=request.headers.get('X-FDGC-Time','');signature=request.headers.get('X-FDGC-Signature','')
        secret=os.getenv('GRAYCLIFF_BRIDGE_SECRET','') or store.token
        value='fdgc-mail-bridge-v1\n'+ts+'\nPOST\n'+path+'\n'+hashlib.sha256(raw).hexdigest()
        if not ts.isdigit() or abs(time.time()-int(ts))>300 or not hmac.compare_digest(hmac.new(secret.encode(),value.encode(),hashlib.sha256).hexdigest(),signature):return jsonify({'error':'Unauthorized'}),403
        try:
            p=request.get_json() or {};sid=int(p['sheetId']);rid=int(p['rowId'])
            if sid not in (2515846899388292,8067039099834244):raise ValueError('Only operational jobs support field-document review.')
            result=sync_row(store,sid,rid,force=bool(p.get('refresh')))
            return jsonify(result)
        except Exception:return jsonify({'error':'Field details could not be fully extracted. Source files remain with the office; review the job details before release.'}),400
