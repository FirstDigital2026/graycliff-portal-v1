"""Import retained work-completed totals, never reprice or send historical work."""
import base64, hashlib, io, json, re, sqlite3, time, urllib.parse, zipfile
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

NS={'s':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
TABLE='financial_spreadsheet_imports'

def same_collection(url,root):
    a,b=urllib.parse.urlparse(url),urllib.parse.urlparse(root)
    return a.scheme==b.scheme=='https' and a.netloc==b.netloc and urllib.parse.unquote(a.path)==urllib.parse.unquote(b.path)

def initialize(db):
    with db() as c:c.execute(f'''CREATE TABLE IF NOT EXISTS {TABLE} (
        source_key TEXT PRIMARY KEY, snapshot TEXT NOT NULL, imported_at REAL NOT NULL)''')

def money(value):
    try:
        n=Decimal(str(value))
        if not n.is_finite() or n<0 or n>9999999999:raise ValueError('Invalid amount')
        return int((n*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
    except (InvalidOperation,TypeError):raise ValueError('Amount is not numeric')

def extract_total(raw):
    """Known unit-code template only. Check the saved total against its saved lines.

    This reads the billed spreadsheet's amounts, including its actual total range;
    it does not apply today's rates or execute workbook code/external references.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if sum(i.file_size for i in z.infolist())>30000000:raise ValueError('Workbook exceeds inspection limit')
        if any(n.startswith('xl/externalLinks/') for n in z.namelist()):raise ValueError('External workbook references need review')
        ss=[]
        if 'xl/sharedStrings.xml' in z.namelist():ss=[''.join(e.itertext()) for e in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        def text(c):
            if c is None:return ''
            if c.get('t')=='inlineStr':return ''.join(c.find('s:is',NS).itertext())
            v=c.find('s:v',NS);v=v.text if v is not None else ''
            return ss[int(v)] if c.get('t')=='s' and v else v
        found=[]
        for path in z.namelist():
            if not re.fullmatch(r'xl/worksheets/sheet\d+\.xml',path):continue
            cells={c.get('r'):c for c in ET.fromstring(z.read(path)).findall('.//s:c',NS)}
            codes={col:text(cells.get(col+'1')).strip() for col in 'BCDEFGHIJKLMNOPQR'}
            if sum(bool(re.fullmatch(r'[A-Z]{2}\d{2}[A-Z]?',v)) for v in codes.values())<8:continue
            totals=[int(re.search(r'\d+',ref)[0]) for ref,c in cells.items() if ref.startswith('S') and text(c).strip().lower()=='totals']
            for row in totals:
                n=row+1;ref='S'+str(n);c=cells.get(ref)
                if c is None or text(c)=='':continue
                f=c.find('s:f',NS);formula=(f.text or '').upper().replace('$','').replace(' ','') if f is not None else ''
                match=re.fullmatch(r'SUM\(([B-R])'+str(n)+r':([B-R])'+str(n)+r'\)',formula)
                if not match:raise ValueError('Unrecognized grand-total formula at '+ref)
                start,end=match.groups();lines=[];exact=Decimal(0)
                for col in map(chr,range(ord(start),ord(end)+1)):
                    v=text(cells.get(col+str(n)))
                    if v=='':raise ValueError('A priced total line is missing')
                    amount=money(v);exact+=Decimal(v)
                    qty=text(cells.get(col+str(row))) or '0'
                    try:qty=float(Decimal(qty))
                    except InvalidOperation:raise ValueError('A quantity total is missing')
                    lines.append({'code':codes[col],'quantity':qty,'amountCents':amount})
                total=money(text(c))
                if abs(total-money(exact))>1:raise ValueError('Saved total does not reconcile to its included dollar lines')
                found.append({'amountCents':total,'lines':lines,'sourceCell':path+'!'+ref,
                    'formula':formula,'fileSha256':hashlib.sha256(raw).hexdigest()})
        if len(found)!=1:raise ValueError('No unique priced work-completed total was found')
        return found[0]

def normalized(value):
    value=str(value).lower().replace('’',"'")
    for a,b in [('street','st'),('road','rd'),('drive','dr'),('highway','hwy'),('court','ct'),('lane','ln'),('boulevard','blvd'),('avenue','ave'),('circle','cir'),('place','pl'),('trail','trl'),('parkway','pkwy'),('mount','mt')]:
        value=re.sub(r'\b'+a+r'\b',b,value)
    value=re.sub(r'\bcrq\s*(\d+)\b',r'crq\1',value)
    return re.sub(r'[^a-z0-9]+',' ',value).strip()

def _references(text):
    return {
        'crq':set(re.findall(r'\bcrq\s*(\d+)\b',text)),
        'pid':set(re.findall(r'\bpid\s*(\d{6,})\b',text)),
        'node':set(re.findall(r'\b\d+[a-z]\d{1,3}[a-z]?\b',text)),
    }


def _same_node(left,right):
    return left==right or left+'e'==right or right+'e'==left


def _conflicting_references(left,right):
    for kind in ('crq','pid'):
        if left[kind] and right[kind] and left[kind].isdisjoint(right[kind]):
            return True
    a,b=left['node'],right['node']
    return bool(a and b and not any(_same_node(x,y) for x in a for y in b))


def _street_address(text):
    if not re.match(r'^\d{1,6}[a-z]? [a-z]',text):
        return None
    # A trailing job reference can be present on either version of the address.
    location=re.sub(r'(?: (?:crq\s*\d+|pid\s*\d{6,}|\d+[a-z]\d{1,3}[a-z]?))+$','',text)
    # A portal title may include a city after the street. Keep directional
    # suffixes and unit numbers, which can identify different locations.
    match=re.match(r'^(\d{1,6}[a-z]?(?: [a-z0-9]+){1,8}? (?:st|rd|dr|hwy|ct|ln|blvd|ave|cir|pl|trl|pkwy|trace|way)\b'
                   r'(?: (?:ne|nw|se|sw|n|s|e|w|ext)\b)?(?: (?:unit|apt|suite|lot) [a-z0-9]+)?)',location)
    if not match:
        return location,''
    locality=location[match.end():].strip()
    locality=re.sub(r'\bsc(?: \d{5}(?: \d{4})?)?$','',locality).strip()
    return match[1],locality


def _verified_street_typo(left, right):
    """Allow one mistyped letter only with a separately verified PID."""
    left_street, left_city = left
    right_street, right_city = right
    if left_city and right_city and left_city != right_city:
        return False
    left_parts, right_parts = left_street.split(), right_street.split()
    if len(left_parts) != len(right_parts) or len(left_parts) < 3:
        return False
    if left_parts[0] != right_parts[0] or left_parts[-1] != right_parts[-1]:
        return False
    differences = [(a,b) for a,b in zip(left_parts,right_parts) if a != b]
    if len(differences) != 1:
        return False
    a,b = sorted(differences[0],key=len)
    if not (a.isalpha() and b.isalpha() and len(a) >= 5):
        return False
    if len(a) == len(b):
        return sum(x != y for x,y in zip(a,b)) == 1
    return len(b) == len(a) + 1 and any(b[:i]+b[i+1:] == a for i in range(len(b)))


def match_job(filename,jobs,subject=''):
    name=re.sub(r'\.xlsx$','',filename,flags=re.I)
    parens=re.search(r'\((.+)\)',name)
    if parens:name=parens.group(1)
    name=re.sub(r'^work[ _-]*completed(?:[ _-]*spreadsheet)?[ _-]*','',name,flags=re.I)
    name=normalized(name.strip(' ()'))
    name=re.sub(r'\b(?:cell tower|event)\b','',name).strip()
    if not name:return None
    file_refs,email_refs=_references(name),_references(normalized(subject))
    main_subject = re.sub(r'^(?:(?:re|fw|fwd):\s*|\[external\]\s*)+', '', subject.strip(), flags=re.I)
    leading_pid = re.match(r'^(\d{7,12})\s+(?=\d{1,6}\s)', main_subject)
    if leading_pid:
        email_refs['pid'].add(leading_pid[1])
    if _conflicting_references(file_refs,email_refs):return None
    address=_street_address(name)
    confirmed_node=''
    if len(file_refs['node'])==len(email_refs['node'])==1:
        node=next(iter(email_refs['node']))
        if node.endswith('e'):
            confirmed_node=node
    candidates=[]
    identified=[]
    node_candidates=0
    for j in jobs:
        title=normalized(j['title']);parts=[normalized(x) for x in re.split(r'[·|]',j['title'])]
        refs=_references(title)
        refs['pid'].update(part for part in parts if re.fullmatch(r'\d{6,}',part))
        if _conflicting_references(file_refs,refs) or _conflicting_references(email_refs,refs):continue
        job_addresses={value for part in parts if (value:=_street_address(part))}
        same_address=bool(address and any(
            street==address[0] and (not locality or not address[1] or locality==address[1])
            for street,locality in job_addresses
        ))
        if address and len(email_refs['pid']) == 1 and email_refs['pid'] <= refs['pid'] and not same_address:
            same_address = any(_verified_street_typo(address, stored) for stored in job_addresses)
        if address and job_addresses and not same_address:continue
        exact_title=name==title or name in parts
        # A CRQ in the workbook can identify a job directly. A PID from the
        # email can narrow a location match but cannot replace the location.
        exact_crq=bool(file_refs['crq'] & refs['crq'])
        exact_pid=bool((file_refs['pid'] | email_refs['pid']) & refs['pid'])
        # Road-only outage filenames may omit the final E. Require the full
        # node in the issued email and as a standalone part of the job title.
        node_match=not address and not job_addresses and refs['node']=={confirmed_node}
        if node_match:
            node_candidates+=1
        node_only=node_match and confirmed_node in parts
        if exact_crq or exact_title or same_address or node_only:
            candidates.append(j)
            if exact_crq or exact_pid:
                identified.append(j)
    if not identified and node_candidates>1:return None
    matches=identified or candidates
    return matches[0] if len(matches)==1 else None

def save_candidates(db,candidates):
    initialize(db);saved=0;conflicts=0
    for key,versions in candidates.items():
        versions.sort(key=lambda x:x['sentAt'],reverse=True)
        amounts={x['amountCents'] for x in versions}
        if len(amounts)>1 and not re.search(r'\b(revised|corrected|updated|revision)\b',versions[0]['subject'],re.I):
            with db() as c:c.execute(f'INSERT OR REPLACE INTO {TABLE} VALUES(?,?,?)',(key,json.dumps({'sourceKey':key,'amountCents':None,'importIssue':'Conflicting sent spreadsheet totals'}),time.time()))
            conflicts+=1;continue
        record=versions[0];record['versionsFound']=len(versions)
        with db() as c:c.execute(f'INSERT OR REPLACE INTO {TABLE} VALUES(?,?,?)',(key,json.dumps(record),time.time()))
        saved+=1
    return {'imported':saved,'conflicts':conflicts}

def scan(db,store,mailbox,progress=print):
    import graph_import as graph
    initialize(db);jobs=[]
    for sh in store.list_sheets():
        if sh['name'] not in ('Completed Small Projects Graycliff','Small Projects Graycliff - Florence','Small Projects Graycliff - Columbia'):continue
        sheet=store.get_sheet(sh['id']);cols={c['id']:c['title'] for c in sheet['columns']}
        for row in sheet.get('rows',[]):
            v={cols[c['columnId']]:c.get('value','') for c in row['cells']};title=v.get('Task Name','')
            if not title or v.get('Status')=='Canceled':continue
            sid=str(v.get('Portal Billing Source Sheet') or sh['id']);rid=str(v.get('Portal Billing Source Row') or row['id'])
            jobs.append({'title':title,'sourceKey':sid+':'+rid,'sheetId':sid,'rowId':rid,'jobStatus':v.get('Status','')})
    user=urllib.parse.quote(mailbox,safe='');root=graph.GRAPH_ROOT+'/users/'+user+'/messages'
    query=urllib.parse.urlencode({'$search':'"work completed"','$top':100,'$select':'id,subject,from,toRecipients,ccRecipients,sentDateTime,receivedDateTime,hasAttachments'})
    token=graph.access_token();url=root+'?'+query;messages=[]
    while url:
        if not same_collection(url,root):raise ValueError('Unexpected message pagination source')
        result=graph._request('GET',url,token=token);messages.extend(result.get('value',[]));url=result.get('@odata.nextLink','')
    candidates={};unmatched=[];errors=[];inspected=0
    for index,m in enumerate(messages):
        sender=m.get('from',{}).get('emailAddress',{}).get('address','').lower()
        if not sender.endswith('@firstdigitalsc.com') or re.search(r'\bTEST ONLY\b',m['subject'],re.I) or not m.get('hasAttachments'):continue
        recipients=(m.get('toRecipients') or [])+(m.get('ccRecipients') or [])
        if not any(x.get('emailAddress',{}).get('address','').lower().endswith('@graycliffent.com') for x in recipients):continue
        mid=urllib.parse.quote(m['id'],safe='');attachroot=root+'/'+mid+'/attachments'
        attachments=graph._request('GET',attachroot+'?$top=100&$select=id,name,size,isInline',token=token).get('value',[])
        for a in attachments:
            if not re.search(r'work[ _-]*completed.*\.xlsx$',a['name'],re.I) or a.get('isInline'):continue
            job=match_job(a['name'],jobs,m.get('subject',''))
            if not job:unmatched.append(a['name']);continue
            try:
                if a.get('size',0)>15000000:raise ValueError('Workbook exceeds size limit')
                aid=urllib.parse.quote(a['id'],safe='');item=graph._request('GET',attachroot+'/'+aid,token=token)
                raw=base64.b64decode(item['contentBytes']);record=extract_total(raw)
                record.update(job);record.update({'source':'Work completed spreadsheet','sourceFile':a['name'],
                    'sentAt':m.get('sentDateTime') or m['receivedDateTime'],'messageId':m['id'],'attachmentId':a['id'],'subject':m['subject']})
                candidates.setdefault(job['sourceKey'],[]).append(record);inspected+=1
            except Exception as e:errors.append({'file':a['name'],'reason':str(e)[:180]})
        if index%20==0:progress(json.dumps({'messagesChecked':index+1,'messagesFound':len(messages),'matchedJobs':len(candidates)}),flush=True)
    result=save_candidates(db,candidates)
    if not errors:
        with db() as c:
            old=c.execute(f'SELECT source_key FROM {TABLE}').fetchall()
            for row in old:
                if row['source_key'] not in candidates:c.execute(f'DELETE FROM {TABLE} WHERE source_key=?',(row['source_key'],))
    result.update({'messagesFound':len(messages),'inspectedFiles':inspected,'unmatchedFiles':sorted(set(unmatched)),'errors':errors})
    progress(json.dumps(result),flush=True);return result

if __name__=='__main__':
    import argparse,os
    from contextlib import contextmanager
    from smartsheet_api import SmartsheetClient
    p=argparse.ArgumentParser();p.add_argument('--mailbox',required=True);args=p.parse_args()
    @contextmanager
    def db():
        c=sqlite3.connect(os.getenv('DATA_PATH','/tmp/graycliff.db'),timeout=30);c.row_factory=sqlite3.Row
        try:
            with c:yield c
        finally:c.close()
    scan(db,SmartsheetClient(),args.mailbox)
