from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from typing import List, Optional
from pypdf import PdfReader, PdfWriter
from PIL import Image
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader
import fitz, zipfile, tempfile, shutil, subprocess, os, io, csv, json, re, uuid, html

BASE=Path(__file__).resolve().parent
ROOT=BASE.parent
STORAGE=ROOT/'storage'; STORAGE.mkdir(exist_ok=True)
CATALOG=json.loads((BASE/'catalog.json').read_text())
app=FastAPI(title='PDFGO Web',version='1.0.0',description='PDFGO document conversion service')
app.mount('/static',StaticFiles(directory=BASE/'static'),name='static')

@app.get('/',response_class=HTMLResponse)
def home(): return (BASE/'templates'/'index.html').read_text(encoding='utf-8')
@app.get('/api/health')
def health():
 return {'status':'ok','service':'PDFGO Web','tools':len(CATALOG),'libreoffice':shutil.which('libreoffice') is not None,'max_upload_mb':100}
@app.get('/api/tools')
def tools(): return CATALOG

ALLOWED_MAX=100*1024*1024

def safe_stem(name): return re.sub(r'[^\w.-]+','_',Path(name).stem,flags=re.UNICODE)[:90] or 'converted'
def read_upload(upload):
 data=upload.file.read()
 if not data: raise ValueError(f'{upload.filename}: empty file')
 if len(data)>ALLOWED_MAX: raise ValueError(f'{upload.filename}: file exceeds 100 MB')
 return data

def ranges(spec,total):
 out=[]
 for token in (spec or '').split(','):
  token=token.strip()
  if not token: continue
  m=re.fullmatch(r'(\d*)\s*-\s*(\d*)|(\d+)',token)
  if not m: raise ValueError(f'Invalid page range: {token}')
  if m.group(3): a=b=int(m.group(3))
  else: a=int(m.group(1) or 1); b=int(m.group(2) or total)
  if a<1 or b<a or b>total: raise ValueError(f'Page range {token} outside 1-{total}')
  out.extend(range(a-1,b))
 if not out: raise ValueError('Please enter page numbers or ranges, e.g. 1,3,5-8')
 return list(dict.fromkeys(out))

def save_bytes(data,name):
 p=STORAGE/f'{uuid.uuid4().hex}_{name}'
 p.write_bytes(data); return p

def libreoffice_convert(files,out_ext):
 with tempfile.TemporaryDirectory() as td:
  inp=Path(td)/'in'; out=Path(td)/'out'; inp.mkdir(); out.mkdir()
  for name,data in files: (inp/name).write_bytes(data)
  cmd=['libreoffice','-env:UserInstallation=file://'+str(Path(td)/'profile'),'--headless','--convert-to',out_ext,'--outdir',str(out)]+[str(inp/name) for name,_ in files]
  proc=subprocess.run(cmd,capture_output=True,text=True,timeout=120)
  results=list(out.glob('*'))
  if proc.returncode or not results: raise ValueError('Office conversion failed. '+(proc.stderr or proc.stdout)[-400:])
  result=results[0]
  return result.read_bytes(),result.name

def image_to_pdf(files,dpi=150):
 output=io.BytesIO(); imgs=[]
 for name,data in files:
  if Path(name).suffix.lower()=='.svg':
   import cairosvg
   data=cairosvg.svg2png(bytestring=data,output_width=1800)
  if Path(name).suffix.lower() in ('.heic','.heif'):
   try:
    import pillow_heif
    pillow_heif.register_heif_opener()
   except ImportError: raise ValueError('HEIC support requires pillow-heif. Install it with: pip install pillow-heif')
  im=Image.open(io.BytesIO(data));
  if im.mode not in ('RGB','L'): 
   bg=Image.new('RGB',im.size,'white'); bg.paste(im,mask=im.getchannel('A')); im=bg
  elif im.mode=='L': im=im.convert('RGB')
  imgs.append(im.copy())
 if not imgs: raise ValueError('No supported images found')
 imgs[0].save(output,format='PDF',save_all=True,append_images=imgs[1:],resolution=max(72,min(300,int(dpi))))
 return output.getvalue()

def render_pdf(data,fmt,quality=90,dpi=150):
 doc=fitz.open(stream=data,filetype='pdf'); z=io.BytesIO()
 if len(doc)==1:
  pix=doc[0].get_pixmap(matrix=fitz.Matrix(dpi/72,dpi/72),alpha=False)
  im=Image.frombytes('RGB',[pix.width,pix.height],pix.samples); im.save(z,format=fmt.upper(),quality=quality)
  return z.getvalue(),fmt
 with zipfile.ZipFile(z,'w',zipfile.ZIP_DEFLATED) as archive:
  for i,page in enumerate(doc):
   pix=page.get_pixmap(matrix=fitz.Matrix(dpi/72,dpi/72),alpha=False)
   im=Image.frombytes('RGB',[pix.width,pix.height],pix.samples); b=io.BytesIO(); im.save(b,format=fmt.upper(),quality=quality)
   archive.writestr(f'page_{i+1:03}.{fmt}',b.getvalue())
 return z.getvalue(),'zip'

def text_pdf(text):
 with tempfile.NamedTemporaryFile(suffix='.pdf',delete=False) as f: name=f.name
 c=canvas.Canvas(name,pagesize=A4); w,h=A4; y=h-48
 try: pdfmetrics.registerFont(TTFont('Cairo',str(BASE/'static'/'cairo.ttf'))); font='Cairo'
 except: font='Helvetica'
 c.setFont(font,10)
 for line in text.splitlines() or ['']:
  # wrap long lines without relying on a font-specific width calculation
  for chunk in [line[i:i+95] for i in range(0,max(1,len(line)),95)]:
   if y<45: c.showPage(); c.setFont(font,10); y=h-48
   c.drawString(42,y,chunk); y-=15
 c.save(); data=Path(name).read_bytes(); Path(name).unlink(missing_ok=True); return data

def convert(slug,files,opts):
 first_name,first=files[0]; stem=safe_stem(first_name); ext=Path(first_name).suffix.lower().lstrip('.')
 if slug=='pdf-merge':
  w=PdfWriter()
  for _,data in files: w.append(io.BytesIO(data))
  b=io.BytesIO(); w.write(b); return b.getvalue(),stem+'_merged.pdf','application/pdf'
 if slug in ('pdf-split','pdf-extract-pages'):
  r=PdfReader(io.BytesIO(first)); total=len(r.pages); selected=ranges(opts.get('ranges') or ('1-'+str(total) if slug=='pdf-split' else ''),total)
  if slug=='pdf-extract-pages':
   w=PdfWriter(); [w.add_page(r.pages[i]) for i in selected]; b=io.BytesIO(); w.write(b); return b.getvalue(),stem+'_pages.pdf','application/pdf'
  z=io.BytesIO()
  with zipfile.ZipFile(z,'w',zipfile.ZIP_DEFLATED) as a:
   for i in selected:
    w=PdfWriter(); w.add_page(r.pages[i]); b=io.BytesIO(); w.write(b); a.writestr(f'{stem}_page_{i+1}.pdf',b.getvalue())
  return z.getvalue(),stem+'_split.zip','application/zip'
 if slug=='pdf-compress':
  doc=fitz.open(stream=first,filetype='pdf'); level=opts.get('compression','medium'); garbage=4 if level=='high' else 2
  data=doc.tobytes(garbage=garbage,deflate=True,clean=True); return data,stem+'_compressed.pdf','application/pdf'
 if slug=='pdf-ocr':
  import pytesseract
  from pypdf import PdfReader, PdfWriter
  doc=fitz.open(stream=first,filetype='pdf'); writer=PdfWriter(); language=opts.get('ocr_lang','ara+eng')
  for page in doc:
   pix=page.get_pixmap(matrix=fitz.Matrix(2,2),alpha=False); image=Image.frombytes('RGB',[pix.width,pix.height],pix.samples)
   try: searchable=pytesseract.image_to_pdf_or_hocr(image,extension='pdf',lang=language)
   except Exception as e: raise ValueError('OCR engine/language unavailable: '+str(e))
   reader=PdfReader(io.BytesIO(searchable)); writer.add_page(reader.pages[0])
  b=io.BytesIO(); writer.write(b); return b.getvalue(),stem+'_searchable.pdf','application/pdf'
 if slug=='pdf-extract-images':
  doc=fitz.open(stream=first,filetype='pdf'); z=io.BytesIO()
  with zipfile.ZipFile(z,'w',zipfile.ZIP_DEFLATED) as a:
   n=0
   for pi,page in enumerate(doc):
    for img in page.get_images(full=True):
     x=doc.extract_image(img[0]); n+=1; a.writestr(f'page_{pi+1}_image_{n}.{x["ext"]}',x['image'])
  if n==0: raise ValueError('No embedded images found in this PDF')
  return z.getvalue(),stem+'_images.zip','application/zip'
 if slug=='pdf-to-txt':
  doc=fitz.open(stream=first,filetype='pdf'); return '\n\n'.join(p.get_text() for p in doc).encode('utf-8'),stem+'.txt','text/plain'
 if slug=='pdf-to-html':
  doc=fitz.open(stream=first,filetype='pdf'); body=''.join('<section><h2>Page '+str(i+1)+'</h2><pre>'+html.escape(p.get_text())+'</pre></section>' for i,p in enumerate(doc)); data=('<!doctype html><meta charset="utf-8"><title>'+stem+'</title>'+body).encode(); return data,stem+'.html','text/html'
 if slug in ('pdf-to-jpg','pdf-to-png','pdf-to-webp'):
  fmt={'pdf-to-jpg':'jpeg','pdf-to-png':'png','pdf-to-webp':'webp'}[slug]; data,out=render_pdf(first,fmt,int(opts.get('quality',90)),int(opts.get('dpi',150))); return data,stem+'.'+out if out!='zip' else stem+'_pages.zip','application/zip' if out=='zip' else 'image/'+('jpeg' if fmt=='jpeg' else fmt)
 if slug in ('images-to-pdf','jpg-to-pdf','png-to-pdf','webp-to-pdf','heic-to-pdf','bmp-to-pdf','gif-to-pdf'):
  return image_to_pdf(files,int(opts.get('dpi',150))),stem+'.pdf','application/pdf'
 if slug in ('png-to-jpg','webp-to-jpg','heic-to-jpg','jpg-to-png','heic-to-png','jpg-to-webp','svg-to-png','svg-to-jpg'):
  fmt={'png-to-jpg':'JPEG','webp-to-jpg':'JPEG','heic-to-jpg':'JPEG','jpg-to-png':'PNG','heic-to-png':'PNG','jpg-to-webp':'WEBP','svg-to-png':'PNG','svg-to-jpg':'JPEG'}[slug]
  if ext=='svg':
   import cairosvg
   raw=cairosvg.svg2png(bytestring=first,output_width=1800)
   im=Image.open(io.BytesIO(raw))
  else: im=Image.open(io.BytesIO(first))
  if fmt=='JPEG' and im.mode not in ('RGB','L'):
   bg=Image.new('RGB',im.size,'white'); bg.paste(im,mask=im.getchannel('A')); im=bg
  elif fmt=='JPEG': im=im.convert('RGB')
  out=io.BytesIO(); im.save(out,format=fmt,quality=int(opts.get('quality',90))); e=fmt.lower().replace('jpeg','jpg'); return out.getvalue(),stem+'.'+e,'image/'+e
 if slug=='txt-to-pdf': return text_pdf(first.decode('utf-8-sig',errors='replace')),stem+'.pdf','application/pdf'
 if slug=='epub-to-pdf':
  from html.parser import HTMLParser
  class TextCollector(HTMLParser):
   def __init__(self): super().__init__(); self.parts=[]
   def handle_data(self,data):
    value=data.strip()
    if value: self.parts.append(value)
  try:
   with zipfile.ZipFile(io.BytesIO(first)) as book:
    names=[n for n in book.namelist() if n.lower().endswith(('.xhtml','.html','.htm'))]
    text_parts=[]
    for n in names:
     parser=TextCollector(); parser.feed(book.read(n).decode('utf-8',errors='replace')); text_parts.append('\n'.join(parser.parts))
   if not text_parts: raise ValueError('No readable text chapters found in EPUB')
   return text_pdf('\n\n'.join(text_parts)),stem+'.pdf','application/pdf'
  except zipfile.BadZipFile: raise ValueError('Invalid EPUB archive')
 if slug in ('word-to-pdf','excel-to-pdf','powerpoint-to-pdf','odt-to-pdf','html-to-pdf','rtf-to-pdf','csv-to-pdf','markdown-to-pdf'):
  return (*((lambda x:(x[0],stem+'.pdf','application/pdf'))(libreoffice_convert(files,'pdf'))),)
 if slug=='docx-to-txt':
  from docx import Document
  d=Document(io.BytesIO(first)); return '\n'.join(p.text for p in d.paragraphs).encode(),stem+'.txt','text/plain'
 if slug=='pdf-to-word':
  doc=fitz.open(stream=first,filetype='pdf'); from docx import Document
  d=Document()
  for p in doc:
   for line in p.get_text().splitlines(): d.add_paragraph(line)
  b=io.BytesIO(); d.save(b); return b.getvalue(),stem+'.docx','application/vnd.openxmlformats-officedocument.wordprocessingml.document'
 if slug=='pdf-to-excel':
  import pandas as pd
  doc=fitz.open(stream=first,filetype='pdf'); rows=[]
  for p in doc:
   for line in p.get_text().splitlines(): rows.append([line])
  b=io.BytesIO(); pd.DataFrame(rows).to_excel(b,index=False,header=False); return b.getvalue(),stem+'.xlsx','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
 if slug=='pdf-to-csv':
  doc=fitz.open(stream=first,filetype='pdf'); rows=[[line] for p in doc for line in p.get_text().splitlines()]; b=io.StringIO(); csv.writer(b).writerows(rows); return ('\ufeff'+b.getvalue()).encode('utf-8'),stem+'.csv','text/csv'
 if slug=='pdf-to-rtf':
  doc=fitz.open(stream=first,filetype='pdf'); text='\\par '.join(html.escape(p.get_text()).replace('\\','\\\\').replace('{','\\{').replace('}','\\}') for p in doc); return ('{\\rtf1\\ansi '+text+'}').encode(),stem+'.rtf','application/rtf'
 if slug in ('pdf-to-powerpoint',):
  from pptx import Presentation
  from pptx.util import Inches
  doc=fitz.open(stream=first,filetype='pdf'); prs=Presentation()
  for p in doc:
   pix=p.get_pixmap(matrix=fitz.Matrix(1.5,1.5),alpha=False); img=io.BytesIO(pix.tobytes('png')); slide=prs.slides.add_slide(prs.slide_layouts[6]); slide.shapes.add_picture(img,0,0,width=prs.slide_width,height=prs.slide_height)
  b=io.BytesIO(); prs.save(b); return b.getvalue(),stem+'.pptx','application/vnd.openxmlformats-officedocument.presentationml.presentation'
 if slug=='svg-to-pdf':
  import cairosvg
  return cairosvg.svg2pdf(bytestring=first),stem+'.pdf','application/pdf'
 if slug=='pdf-to-epub':
  doc=fitz.open(stream=first,filetype='pdf'); pages=[p.get_text() for p in doc]; book=io.BytesIO()
  with zipfile.ZipFile(book,'w') as z:
   z.writestr('mimetype','application/epub+zip',compress_type=zipfile.ZIP_STORED)
   z.writestr('META-INF/container.xml','<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
   manifest=''.join(f'<item id="p{i}" href="p{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(pages)))
   spine=''.join(f'<itemref idref="p{i}"/>' for i in range(len(pages)))
   z.writestr('OEBPS/content.opf',f'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">{uuid.uuid4()}</dc:identifier><dc:title>{html.escape(stem)}</dc:title><dc:language>en</dc:language></metadata><manifest>{manifest}</manifest><spine>{spine}</spine></package>')
   for i,text in enumerate(pages): z.writestr(f'OEBPS/p{i}.xhtml',f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Page {i+1}</title></head><body><pre>{html.escape(text)}</pre></body></html>')
  return book.getvalue(),stem+'.epub','application/epub+zip'
 if slug=='pdf-to-pdfa':
  gs=shutil.which('gs'); profile='/usr/share/color/icc/ghostscript/srgb.icc'
  if not gs or not Path(profile).exists(): raise ValueError('Ghostscript and an sRGB ICC profile are required for PDF/A conversion.')
  with tempfile.TemporaryDirectory() as td:
   src=Path(td)/'source.pdf'; dst=Path(td)/'archival.pdf'; src.write_bytes(first)
   cmd=[gs,'-dPDFA=2','-dBATCH','-dNOPAUSE','-dNOOUTERSAVE','-sDEVICE=pdfwrite','-dPDFACompatibilityPolicy=1',f'-sOutputFile={dst}',f'-sColorConversionStrategy=RGB',f'-sOutputICCProfile={profile}',str(src)]
   proc=subprocess.run(cmd,capture_output=True,text=True,timeout=120)
   if proc.returncode or not dst.exists(): raise ValueError('PDF/A conversion failed: '+proc.stderr[-300:])
   return dst.read_bytes(),stem+'_PDF-A.pdf','application/pdf'
 # Fallback through LibreOffice for office-compatible formats
 try:
  out_ext={'pdf-to-word':'docx','pdf-to-excel':'xlsx','pdf-to-powerpoint':'pptx'}.get(slug)
  if out_ext:
   data,name=libreoffice_convert(files,out_ext); return data,name,'application/octet-stream'
 except Exception: pass
 raise ValueError(f'{slug} is not implemented on this server yet.')

@app.post('/api/convert')
async def api_convert(slug:str=Form(...),files:List[UploadFile]=File(...),ranges:str=Form(''),compression:str=Form('medium'),quality:int=Form(90),dpi:int=Form(150),ocr_lang:str=Form('ara+eng')):
 spec=next((x for x in CATALOG if x['slug']==slug),None)
 if not spec: raise HTTPException(404,'Unknown conversion tool')
 if not files: raise HTTPException(400,'Upload at least one file')
 if len(files)>30: raise HTTPException(400,'Maximum 30 files per conversion')
 staged=[]
 try:
  for f in files:
   data=read_upload(f); ext=Path(f.filename or '').suffix.lower().lstrip('.')
   if spec['ext'] and ext not in spec['ext'] and not (slug=='images-to-pdf' and ext in ['tif','tiff']):
    raise ValueError(f'Unsupported input format: .{ext or "(none)"}')
   staged.append((f.filename or 'upload',data))
  if len(staged)<spec.get('min',1): raise ValueError(f"This tool requires at least {spec['min']} files")
  data,name,mime=convert(slug,staged,{'ranges':ranges,'compression':compression,'quality':quality,'dpi':dpi,'ocr_lang':ocr_lang})
  path=save_bytes(data,name)
  return FileResponse(path,media_type=mime,filename=name,headers={'X-Output-Name':name,'Access-Control-Expose-Headers':'X-Output-Name'})
 except HTTPException: raise
 except Exception as e: raise HTTPException(400,str(e))
