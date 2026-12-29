"""Recover a current survey title on an already verified, held fiber plan.

The worker never opens URLs or writes files. Only site fields leave it.
A missed or ambiguous reading leaves the existing office check in place.
"""
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys


_MAX_BYTES = 12 * 1024 * 1024
_PLAN = re.compile(r'(?:^|[_ -])(?:FWM|AFTER[_ -]FIBER)\.pdf$', re.I)
_DESIGN = re.compile(
    r'(\d{7,12}) AFTER (?:NODE *: *|NODE )?\d[A-Z]\d{1,3}E '
    r'(?:INSTANCE *: *|INSTANCE )?[A-Z]{3,8} PAGE 1 *(?:OF|/) *\d+', re.I)
_STREET = re.compile(r"([1-9]\d{0,5}) +([A-Z0-9][A-Z0-9 .'-]{2,75})", re.I)
_CITY = re.compile(r"([A-Z][A-Z .'-]{1,34}?)[,. ]+ *(SC|NC) +(\d{5})(?:-\d{4})?", re.I)


def _fields(pid, street, place):
    street = ' '.join(street.upper().split())
    location = _CITY.fullmatch(' '.join(place.upper().split()))
    if not (re.fullmatch(r'\d{7,12}',pid) and _STREET.fullmatch(street) and location):
        return {}
    return {'pid':pid, 'address':street, 'city':location[1], 'state':location[2], 'zip':location[3]}


def _free_text(text):
    """Require the labeled current survey. Never infer a PID from a plant label."""
    if (not text.lower().startswith('survey info ') or len(text)>1800
            or not re.search(r'\bConstruction Type: *Residential Serviceability\b',text,re.I)
            or not re.search(r'\bProject Status: *In Progress\b',text,re.I)):
        return {}
    pid = re.findall(r'\bPRISM ID: *(\d{7,12})\b',text,re.I)
    sites = re.findall(r'\bAddress: *(.{4,84}?) +Process State:',text,re.I)
    cities = re.findall(r'\bCity/State/Zip: *(.{4,60}?) +Project Status:',text,re.I)
    if (len(pid)!=1 or len(sites)!=1 or len(cities)!=1 or
            len(re.findall(r'\b(?:Address|PRISM ID|City/State/Zip):',text,re.I))!=3):
        return {}
    return _fields(pid[0],sites[0],cities[0])


def _stamp_image(ann):
    """Only a single bounded RGB survey screenshot in the known table layout."""
    from PIL import Image
    normal=ann['/AP']['/N']
    images=normal['/Resources']['/XObject']
    if len(images)!=1:
        return None
    obj=next(iter(images.values())).get_object()
    width,height=int(obj['/Width']),int(obj['/Height'])
    if (obj.get('/Subtype')!='/Image' or obj.get('/ColorSpace')!='/DeviceRGB'
            or obj.get('/BitsPerComponent')!=8 or obj.get('/SMask') or obj.get('/Mask')
            or not (700<=width<=2300 and 290<=height<=960 and 2.35<=width/height<=2.44)):
        return None
    raw=obj.get_data()
    if len(raw)!=width*height*3:
        return None
    return Image.frombytes('RGB',(width,height),raw).convert('L')


def _lines(image,scale):
    """Enlarge the project number, service address and city without the table grid."""
    from PIL import Image
    w,h=image.size
    boxes=((.115,.076,.169,.107),(.855,.134,.991,.168),(.855,.191,.991,.227))
    canvas=Image.new('L',(128*scale,73*scale),255)
    for row,box in enumerate(boxes):
        region=image.crop(tuple(round(edge*dim) for edge,dim in zip(box,(w,h,w,h))))
        enlarged=region.resize((round(region.width*751/w*scale),round(region.height*314/h*scale)),
                               Image.Resampling.BICUBIC if scale in (5,6) else Image.Resampling.LANCZOS)
        if scale in (4,6):
            enlarged=enlarged.point(lambda p:0 if p<115 else 255)
        canvas.paste(enlarged,(10*scale,(8+21*row)*scale))
    return canvas


def _ocr(image):
    """Use the installed English model only. No model or customer data leaves the worker."""
    import pymupdf
    data=Path(sys.prefix)/'share'/'tessdata'
    if not (data/'eng.traineddata').is_file():
        return ''
    rgb=image.convert('RGB')
    pix=pymupdf.Pixmap(pymupdf.csRGB,rgb.width,rgb.height,rgb.tobytes(),False)
    pix.set_dpi(300,300)
    pdf=pix.pdfocr_tobytes(language='eng',tessdata=str(data))
    with pymupdf.open(stream=pdf,filetype='pdf') as output:
        page=output[0]
        rows=[[],[],[]]
        for x,y,_,bottom,word,*_ in page.get_text('words'):
            center=(y+bottom)/(2*page.rect.height)
            rows[0 if center<.32 else 1 if center<.62 else 2].append((x,word))
        return '\n'.join(' '.join(word for _,word in sorted(line)) for line in rows)


def _stamp(ann,pid):
    image=_stamp_image(ann)
    if image is None:
        return {}
    readings=[]
    for scale in (5,7,4,6):
        lines=[' '.join(line.split()) for line in _ocr(_lines(image,scale)).splitlines() if line.strip()]
        if len(lines)!=3:
            continue
        reading=_fields(*lines)
        if not reading:
            continue
        if reading['pid']!=pid or readings and readings[0]!=reading:
            return {}
        readings.append(reading)
        if len(readings)==2:
            return reading
    return {}


def _read(raw):
    from pypdf import PdfReader
    if not raw.startswith(b'%PDF-') or len(raw)>_MAX_BYTES:
        return {}
    doc=PdfReader(io.BytesIO(raw))
    if doc.is_encrypted or not 1<=len(doc.pages)<=150:
        return {}
    page=doc.pages[0]
    annotations=page['/Annots'] if '/Annots' in page else []
    if len(annotations)>300:
        return {}
    labels,stamps,designs=[],[],set()
    for ref in annotations:
        ann=ref.get_object()
        if int(ann.get('/F',0)) & 35:  # Invisible, hidden or not viewable.
            continue
        if ann.get('/Subtype')=='/Stamp':
            stamps.append(ann)
        if ann.get('/Subtype')!='/FreeText':
            continue
        text=' '.join(str(ann.get('/Contents','')).split())
        if re.match(r'^Survey Info\b',text,re.I):
            labels.append(text)
        elif match:=_DESIGN.fullmatch(text):
            designs.add(match[1])
    if len(designs)>1 or len(labels)+len(stamps)!=1:
        return {}
    if labels:
        fields=_free_text(labels[0])
        return fields if not designs or fields.get('pid') in designs else {}
    if stamps and len(designs)==1:
        return _stamp(stamps[0],next(iter(designs)))
    return {}


def _worker(raw):
    if len(raw)>_MAX_BYTES or not raw.startswith(b'%PDF-'):
        return {}
    try:
        result=subprocess.run([sys.executable,'-B',str(Path(__file__).resolve())],input=raw,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,check=True,timeout=12,
                              env={**os.environ,'OMP_THREAD_LIMIT':'1','OMP_NUM_THREADS':'1'})
        fields=json.loads(result.stdout)
        if isinstance(fields,dict) and all(isinstance(v,str) for v in fields.values()):
            return fields
    except (OSError,ValueError,subprocess.SubprocessError):
        pass
    return {}


def held_survey(attachments,documents,street,city,state,normalize):
    """Only exact road and town. A single adjacent digit swap can be corrected."""
    import graph_import as graph
    candidates=[a for a in attachments if not a.get('isInline') and _PLAN.search(str(a.get('name','')))]
    if len(candidates)!=1:
        return {}
    attachment=candidates[0]
    name=attachment['name']
    texts=[text for n,text in documents if n.casefold()==name.casefold()]
    if len(texts)!=1 or not re.search(r'\bFIBER\s+EQUIPMENT\b',texts[0],re.I) or not re.search(r'\bFTTX[_ -]',texts[0],re.I):
        return {}
    decoded=graph.attachment_bytes(attachment)
    fields=_worker(decoded[2]) if decoded else {}
    supplied=_STREET.fullmatch(street)
    printed=_STREET.fullmatch(fields.get('address',''))
    if (not supplied or not printed or not re.fullmatch(r'\d{7,12}',fields.get('pid',''))
            or normalize(supplied[2])!=normalize(printed[2])
            or city.casefold()!=fields.get('city','').casefold() or fields.get('state')!=state):
        return {}
    a,b=supplied[1],printed[1]
    if a!=b and not any(a[:i]+a[i:i+2][::-1]+a[i+2:]==b for i in range(len(a)-1)):
        return {}
    return {'pid':fields['pid'], 'address':b+' '+supplied[2]}


if __name__=='__main__':
    try:
        if sys.platform=='linux':
            import resource
            from intake_pdf_text import apply_reader_limit
            apply_reader_limit(resource)
            resource.setrlimit(resource.RLIMIT_CPU,(10,10))
        result=_read(sys.stdin.buffer.read(_MAX_BYTES+1))
    except Exception:
        result={}
    print(json.dumps(result))
